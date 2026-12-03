"""Fenetre principale : assemblage des zones, aucun travail metier ici.

Chaque slot se contente de traduire un geste en appel de service ou en mise a
jour de modele. Rien de bloquant : la collecte et les runs vivent dans des
QThread, la fenetre ne fait qu'ecouter leurs signaux.
"""

from __future__ import annotations

import os
import time
from copy import deepcopy
from collections import Counter
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QModelIndex,
    QObject,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QSettings,
    QStandardPaths,
    Qt,
    QTimer,
    QUrl,
    Slot,
)
from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QComboBox,
    QDialog,
    QFrame,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QSplitter,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from app_icon import APP_ICON_RELATIVE_PATH, resource_path
from runner.domain.execution_profile import effective_step_overrides
from runner.domain.duration import format_duration
from runner.domain import history, failures as failures_mod
from runner.domain import interpreter as interpreter_mod
from runner.domain.execution_profile import ExecutionProfile, ProfileStore, ProfileValidationError
from runner.domain.models import Kind, Reader, RunRequest, Status, failure_summary
from runner.domain.source import path_of as source_path
from runner.domain.stress import MODE_N_TIMES, MODE_UNTIL_FAIL, StressAttempt, StressSummary
from runner.domain.tree import add_broken_files, build_tree, collapse_single_class
from runner.domain.workspace import (
    MODE_SEQUENTIEL,
    Workspace,
    fichiers_config,
)
from runner.ui.timeouts import seconds as timeout_seconds
from runner.services.run_service import CollectWorker, RunService
from runner.services.stress_service import StressRunWorker
from runner.ui import icons, theme
from runner.ui import tokens as t
from runner.ui.execution_profiles_page import ExecutionProfilesPage
from runner.ui.interpreter_dialog import InterpreterDialog
from runner.ui.marker_bar import MarkerFilter, MarkerExpressionLabel
from runner.ui.qt_safety import tolerate_destruction
from runner.ui.profile_progress import ProfileProgressLabel
from runner.ui.live_profile_model import LiveProfileModel
from runner.ui.tree_mode_header import TreeModeHeader, ProfilePicker
from runner.ui.results_panel import (
    ONGLET_DETAIL,
    ONGLET_LOGS,
    ONGLET_OUTPUT,
    ONGLET_SOURCE,
    ResultsPanel,
)
from runner.ui.run_n_times_dialog import RunNTimesDialog
from runner.ui.tree_model import NODE_ROLE, NODEID_ROLE, TestTreeModel
from runner.ui.widgets import (
    SCOPE_FAILURES,
    SCOPE_TESTS,
    CompassRing,
    EmptyState,
    ElidedButton,
    ErrorDialog,
    LiveDot,
    ReaderBar,
    DivergenceDelegate,
    ReaderHeaderView,
    RemainingPill,
    SearchBar,
    text_input_has_focus,
)

ORG, APP = "PytestRunner", "Runner"
WINDOW_TITLE = "Pytest Runner"

# Cles QSettings. Regroupees ici : une cle ecrite a la main quelque part finit
# par diverger de celle qu'on relit.
K_GEOMETRY = "window/geometry"
K_STATE = "window/state"
K_SPLIT_MAIN = "window/split_main"
K_RECENT = "workspace/recent"
K_LAST = "workspace/last"
K_TREE_COLS = "tree/columns"
K_INTERPRETER = "interpreter/override"
K_THEME = "window/theme"
K_SIDEBAR_COLLAPSED = "window/sidebar_collapsed"
# Fichier de configuration retenu, par workspace. Un projet peut en
# compter plusieurs, et le premier trouve n'est pas forcement le bon.
K_CONFIG = "workspace/config"


# Role interne de QStandardItemModel qui porte les drapeaux d'un element
# (Qt::UserRole - 1). Y ecrire 0 desactive l'entree d'une liste deroulante
# sans passer par une enveloppe QStandardItem (voir _refresh_profile_picker).
_STANDARD_ITEM_FLAGS_ROLE = Qt.UserRole - 1


class _LaunchButtonsSync(QObject):
    """Remesure Run / Pause des que leur police ou leur style change."""

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self.busy = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(window._equalize_launch_buttons)

    @tolerate_destruction(False)
    def eventFilter(self, watched, event):
        if not self.busy and event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._timer.start()
        return False


class MainWindow(QMainWindow):
    """Fenetre unique de l'application."""

    def __init__(self, parent=None, *, run_host=None):
        super().__init__(parent)
        self._run_host = run_host
        self.run_tabs = getattr(run_host, "run_tabs", None)
        self.setWindowTitle(WINDOW_TITLE)
        self.setMinimumSize(800, 560)

        self.settings = QSettings(ORG, APP)
        self.workspace: Workspace | None = None
        self._collection_errors = {}
        self._run_collection_errors = {}
        self._execution_not_run_count = 0
        self._execution_errors = False
        self._collecting = False
        self._recollect_after_interpreter_change = False
        self.service = RunService(self)
        self.history = run_host.history if run_host is not None else history.History()
        # Identifiant du run en cours : partage par tous ses lecteurs,
        # ce qui permet de les retrouver ensemble dans l'historique.
        self._run_id: str | None = None
        self._build_number: int | None = None
        self._collector: CollectWorker | None = None
        self._pending_execution_profile: ExecutionProfile | None = None
        self._matches: list[str] = []
        self._markers_by_nodeid: dict[str, tuple[str, ...]] = {}
        self._match_index = -1
        # Rejouer un run historique peut demander de charger d'abord son
        # workspace. La requete attend alors la fin de la collecte.
        self._pending_history_run = None
        # Reglage global, distinct de celui qu'un workspace peut imposer dans
        # sa configuration -- celui-la garde toujours la priorite.
        self._interpreter_override = ""
        self._unusable_interpreter = ''
        # Statut dont on ne montre que les tests, ou None pour tout montrer.
        self._status_filter: Status | None = None
        self._elapsed = QTimer(self)
        self._elapsed.setInterval(1000)
        self._elapsed.timeout.connect(self._tick)
        self._seconds = 0
        self._main_run_total = 0
        self._sidebar_collapsed = False
        self._active_execution_profile: ExecutionProfile | None = None
        self._running_execution_profile: ExecutionProfile | None = None

        # Un run long tourne souvent pendant qu'on fait autre chose : la
        # notification systeme le signale sans qu'il faille revenir surveiller
        # la fenetre. `isSystemTrayAvailable()` est faux sous un environnement
        # sans bureau (CI, tests offscreen) -- l'icone reste alors invisible,
        # `showMessage()` ne fait rien, et le reste de l'appli continue
        # normalement.
        self._tray = QSystemTrayIcon(icons.icon("mdi.flask-outline"), self)
        if run_host is None and QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.show()

        # "Run until it fails" / "Run N times" : un seul test rejoue plusieurs
        # fois, hors du `RunService` normal -- sinon chaque tentative serait
        # archivee dans l'historique et redeclencherait la notification de fin
        # de run, comme si c'etait un vrai run complet.
        self._stress_worker: StressRunWorker | None = None
        # Verdicts de la derniere serie, tentative par tentative et lecteur par
        # lecteur. Tant qu'elle n'est pas `None`, c'est elle que montrent
        # l'anneau et les pastilles du haut : l'arbre, lui, ne garde que le
        # dernier verdict de l'unique test rejoue -- "1 passed" pour 10 runs.
        self._stress_counts: dict | None = None
        self._stress_previous_counts = None
        self._stress_nodeid = ""
        self._stress_mode = MODE_UNTIL_FAIL
        self._stress_cap = 0
        self._stress_ran = 0
        self._stress_passed = 0
        self._stress_failed: list[StressAttempt] = []

        self.model = TestTreeModel(self)
        self.model.selection_changed.connect(self._on_selection_changed)

        self._build_ui()
        from runner.ui.profile_run_tree import ProfileRunTree
        self.profile_run_tree = ProfileRunTree(self)
        self.service.test_detail.connect(self.results.set_test_detail)
        self.service.reader_finished.connect(self._on_reader_execution_report)
        self.service.profile_test_detail.connect(self._on_profile_test_detail)
        self.service.profile_duration.connect(self._on_profile_test_duration)
        self.service.profile_detail.connect(self._show_profile_detail)
        self.service.profile_execution.connect(self._on_profile_execution)
        self.service.profile_preparing.connect(self._on_profile_preparing)
        self.service.profile_batch_report.connect(self._on_profile_batch_report)
        self.service.profile_output.connect(self._on_profile_output)
        self._build_menus()
        self._connect_service()
        if run_host is None:
            self._restore()
        else:
            self._interpreter_override = run_host._interpreter_override
        self._update_actions()
        if run_host is None:
            from runner.ui.preferences_pages import PreferencesController
            self.preferences = PreferencesController(self)
            from runner.ui.run_tabs import RunTabsController
            self.run_tabs = RunTabsController(self)
        from runner.ui.disabled_tests import DisabledTestsController
        self.disabled_tests = DisabledTestsController(self)
        from runner.ui.tree_results import TreeResultsController
        self.tree_results = TreeResultsController(self)
        from runner.ui.tree_toolbar import TreeToolbarController
        self.tree_tools = TreeToolbarController(self)
        from runner.ui.campaign_run_sync import RunCampaignSync
        self.campaign_sync = RunCampaignSync(self)

    # =====================================================================
    # Construction
    # =====================================================================

    def _build_ui(self) -> None:
        central = QWidget(self)
        racine = QHBoxLayout(central)
        racine.setContentsMargins(0, 0, 0, 0)
        racine.setSpacing(0)

        racine.addWidget(self._build_navigation())

        self.pages = QStackedWidget(central)
        # Les pages masquees ne doivent pas imposer leur largeur ideale a
        # toute la fenetre, notamment en demi-ecran.
        self.pages.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.workspace_page = QWidget(self.pages)
        colonne = QVBoxLayout(self.workspace_page)
        colonne.setContentsMargins(t.SPACE_3, t.SPACE_3, t.SPACE_3, t.SPACE_2)
        colonne.setSpacing(t.SPACE_3)

        command_bar = self._build_command_bar()

        self.interpreter_alert = QFrame()
        self.interpreter_alert.setObjectName("InterpreterAlert")
        alerte = QHBoxLayout(self.interpreter_alert)
        alerte.setContentsMargins(t.SPACE_3, t.SPACE_2, t.SPACE_3, t.SPACE_2)
        self.interpreter_alert_label = QLabel(
            "The configured test interpreter is unavailable.")
        self.interpreter_alert_label.setWordWrap(True)
        self.interpreter_alert_button = QPushButton("Open configuration")
        self.interpreter_alert_button.clicked.connect(
            lambda: self._show_page("python"))
        alerte.addWidget(self.interpreter_alert_label, 1)
        alerte.addWidget(self.interpreter_alert_button)
        self.interpreter_alert.setVisible(False)
        colonne.addWidget(self.interpreter_alert)

        # Le choix des lecteurs porte sur le RUN : il partage donc la rangee
        # des actions Run / Stop / Re-run, plutot que d'occuper une ligne a
        # lui seul au-dessus de l'arbre.
        self.readers_bar = ReaderBar()
        self.readers_bar.changed.connect(self._on_readers_changed)
        run_bar = self._build_run_bar()
        from runner.ui.run_header import StructuredRunHeader
        self.run_header = StructuredRunHeader(self, command_bar, run_bar)
        colonne.insertWidget(0, self.run_header)
        from runner.ui.stress_progress import StressProgress
        self.stress_progress = StressProgress()
        colonne.addWidget(self.stress_progress)

        self.split = QSplitter(Qt.Horizontal, self.workspace_page)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(self._build_left())
        self.split.addWidget(self._build_right())
        # 45/55 : a 40/60 les noms de tests parametres etaient tronques alors
        # que la sortie avait de la place a revendre.
        self.split.setStretchFactor(0, 45)
        self.split.setStretchFactor(1, 55)
        colonne.addWidget(self.split, 1)

        self.pages.addWidget(self.workspace_page)
        if self._run_host is None:
            profiles_root = Path(QStandardPaths.writableLocation(
                QStandardPaths.AppDataLocation)) / "profiles"
            self.profiles_page = ExecutionProfilesPage(ProfileStore(profiles_root), self)
            self.profiles_page.run_requested.connect(self._load_execution_profile)
            self.history_page = self._build_history_page()
            from runner.ui.comparison_page import ComparisonPage
            self.comparison_page = ComparisonPage(self.history, self)
            from runner.ui.qualification_page import QualificationPage
            self.qualification_page = QualificationPage(self.history, self)
            self.history_dashboard.compare_requested.connect(self._open_comparison)
            self.pages.addWidget(self.profiles_page)
            self.pages.addWidget(self.history_page)
            self.pages.addWidget(self.comparison_page)
            self.pages.addWidget(self.qualification_page)
        else:
            # These pages belong to the application, not to each run. Rebuilding
            # History also recreated its result viewers on every new draft.
            self.profiles_page = self._run_host.profiles_page
            self.history_page = self._run_host.history_page
            self.history_dashboard = self._run_host.history_dashboard
            self.comparison_page = self._run_host.comparison_page
            self.qualification_page = self._run_host.qualification_page
        self.python_page = self._build_python_page()
        self.yaml_page = self._build_yaml_page()
        self.pages.addWidget(self.python_page)
        self.pages.addWidget(self.yaml_page)
        racine.addWidget(self.pages, 1)

        self.setCentralWidget(central)
        self._build_status_bar()

    def _build_navigation(self) -> QWidget:
        navigation = QFrame()
        self.navigation = navigation
        navigation.setObjectName("Navigation")
        navigation.setMinimumWidth(220)
        navigation.setMaximumWidth(220)
        colonne = QVBoxLayout(navigation)
        colonne.setContentsMargins(t.SPACE_3, t.SPACE_4, t.SPACE_3, t.SPACE_3)
        colonne.setSpacing(t.SPACE_2)

        self.navigation_title = QLabel("PYTEST RUNNER")
        self.navigation_title.setObjectName("NavigationTitle")
        colonne.addWidget(self.navigation_title)

        self.navigation_logo = QLabel()
        self.navigation_logo.setObjectName("NavigationLogo")
        self.navigation_logo.setAlignment(Qt.AlignCenter)
        app_icon = QApplication.instance().windowIcon()
        if app_icon.isNull():
            app_icon = QIcon(str(resource_path(APP_ICON_RELATIVE_PATH)))
        if not app_icon.isNull():
            self.navigation_logo.setPixmap(app_icon.pixmap(30, 30))
        self.navigation_logo.setToolTip("Pytest Runner")
        self.navigation_logo.hide()
        colonne.addWidget(self.navigation_logo)
        colonne.addSpacing(t.SPACE_4)

        self.nav_buttons = {}
        entrees = (
            ("workspace", "Run Tests", "mdi.play-circle-outline"),
            ("profiles", "Execution Profiles", "mdi.playlist-edit"),
            ("yaml", "YAML Configuration", "mdi.file-cog-outline"),
            ("history", "History", "mdi.history"),
            ("qualification", "Qualification", "mdi.clipboard-check-outline"),
            ("comparison", "Comparison", "mdi.table-search"),
            ("python", "Python Environment", "mdi.language-python"),
            ("console", "Console", "mdi.console"),
            ("help", "Help", "mdi.help-circle-outline"),
            ("settings", "Settings", "mdi.cog-outline"),
        )
        for cle, texte, glyph in entrees:
            bouton = QPushButton(texte)
            bouton.setObjectName("NavigationItem")
            bouton.setCheckable(True)
            bouton.setIcon(icons.icon(glyph, t.TEXT_MUTED))
            bouton.setToolTip(texte)
            bouton.setCursor(Qt.PointingHandCursor)
            if cle == "help":
                # Le guide s'ouvre dans le navigateur : ce bouton n'est pas
                # une page de la fenetre et ne reste pas "selectionne".
                bouton.setCheckable(False)
                bouton.setToolTip("Open the user guide in your browser (F1)")
                bouton.clicked.connect(lambda checked=False: self.open_help())
            else:
                bouton.clicked.connect(lambda checked=False, page=cle: self._show_page(page))
            self.nav_buttons[cle] = bouton
            # Help et Settings restent ensemble en bas : ce sont les pages
            # "a propos de l'outil", separees des pages de travail.
            if cle == "help":
                colonne.addStretch(1)
            colonne.addWidget(bouton)
        utilities = QBoxLayout(QBoxLayout.LeftToRight)
        self.navigation_utilities = utilities
        utilities.setContentsMargins(0, 0, 0, 0)
        utilities.setSpacing(t.SPACE_2)

        self.sidebar_toggle_button = QPushButton()
        self.sidebar_toggle_button.setObjectName("NavigationUtilityIcon")
        self.sidebar_toggle_button.setFixedSize(t.ICON_BUTTON, t.ICON_BUTTON)
        self.sidebar_toggle_button.setToolTip("Collapse sidebar")
        self.sidebar_toggle_button.setCursor(Qt.PointingHandCursor)
        self.sidebar_toggle_button.clicked.connect(self.toggle_sidebar)

        self.page_theme_button = QPushButton()
        self.page_theme_button.setObjectName("NavigationUtilityIcon")
        self.page_theme_button.setFixedSize(t.ICON_BUTTON, t.ICON_BUTTON)
        self.page_theme_button.setIcon(
            icons.icon("mdi.theme-light-dark", t.TEXT_MUTED))
        self.sidebar_toggle_button.setIcon(icons.icon(
            "mdi.chevron-right" if self._sidebar_collapsed
            else "mdi.chevron-left", t.TEXT_MUTED))
        self.page_theme_button.setToolTip("Switch theme")
        self.page_theme_button.setCursor(Qt.PointingHandCursor)
        self.page_theme_button.clicked.connect(self.toggle_theme)
        # Version, auteur et copyright : la fenetre About d'un logiciel diffuse.
        self.about_button = QPushButton()
        self.about_button.setObjectName("NavigationUtilityIcon")
        self.about_button.setFixedSize(t.ICON_BUTTON, t.ICON_BUTTON)
        self.about_button.setIcon(icons.icon("mdi.information-outline", t.TEXT_MUTED))
        self.about_button.setToolTip("About Pytest Runner")
        self.about_button.setAccessibleName("About Pytest Runner")
        self.about_button.setCursor(Qt.PointingHandCursor)
        self.about_button.clicked.connect(self.open_about)
        utilities.addWidget(self.about_button)
        utilities.addWidget(self.page_theme_button)
        utilities.addWidget(self.sidebar_toggle_button)
        utilities.addStretch(1)
        colonne.addLayout(utilities)

        self._sidebar_animation = QParallelAnimationGroup(self)
        self.nav_buttons["workspace"].setChecked(True)
        return navigation

    @Slot()
    def toggle_sidebar(self) -> None:
        self._set_sidebar_collapsed(not self._sidebar_collapsed, animate=True)

    def _set_sidebar_collapsed(self, collapsed: bool, animate: bool = False, *, persist=True) -> None:
        collapsed = bool(collapsed)
        self._sidebar_collapsed = collapsed
        labels = {
            "workspace": "Run Tests",
            "profiles": "Execution Profiles",
            "yaml": "YAML Configuration",
            "history": "History",
            "qualification": "Qualification",
            "comparison": "Comparison",
            "python": "Python Environment",
            "settings": "Settings",
            "console": "Console",
            "help": "Help",
        }
        self.navigation_title.setVisible(not collapsed)
        self.navigation_logo.setVisible(collapsed)
        self.navigation_utilities.setDirection(
            QBoxLayout.TopToBottom if collapsed else QBoxLayout.LeftToRight)
        for key, button in self.nav_buttons.items():
            button.setText("" if collapsed else labels[key])
            button.setProperty("compact", collapsed)
            button.style().unpolish(button)
            button.style().polish(button)
        self.sidebar_toggle_button.setToolTip(
            "Expand sidebar" if collapsed else "Collapse sidebar")
        self.sidebar_toggle_button.setIcon(icons.icon(
            "mdi.chevron-right" if collapsed else "mdi.chevron-left",
            t.TEXT_MUTED))

        start = self.navigation.width()
        end = 56 if collapsed else 220
        self._sidebar_animation.stop()
        while self._sidebar_animation.animationCount():
            self._sidebar_animation.takeAnimation(0).deleteLater()
        if not animate:
            self.navigation.setMinimumWidth(end)
            self.navigation.setMaximumWidth(end)
        else:
            for property_name in (b"minimumWidth", b"maximumWidth"):
                animation = QPropertyAnimation(self.navigation, property_name, self)
                animation.setDuration(110)
                animation.setStartValue(start)
                animation.setEndValue(end)
                animation.setEasingCurve(QEasingCurve.InOutCubic)
                self._sidebar_animation.addAnimation(animation)
            self._sidebar_animation.start()
        if persist:
            self.settings.setValue(K_SIDEBAR_COLLAPSED, collapsed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, 'sidebar_toggle_button'):
            return
        compact = event.size().width() < 1200
        if compact != getattr(self, '_sidebar_compact_for_space', None):
            self._sidebar_compact_for_space = compact
            self._set_sidebar_collapsed(compact or self.settings.value(
                K_SIDEBAR_COLLAPSED, False, type=bool), persist=False)

    def _page_landing(self, title: str, description: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(t.SPACE_6, t.SPACE_6, t.SPACE_6, t.SPACE_6)
        layout.setSpacing(t.SPACE_3)
        heading = QLabel(title)
        heading.setObjectName("PageTitle")
        layout.addWidget(heading)
        copy = QLabel(description)
        copy.setObjectName("Muted")
        copy.setWordWrap(True)
        layout.addWidget(copy)
        return page, layout

    def _build_history_page(self) -> QWidget:
        from runner.ui.history_dashboard import HistoryWindow

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.history_dashboard = HistoryWindow(self.history, page)
        self.history_dashboard.setWindowFlags(Qt.Widget)
        self.history_dashboard.rerun_requested.connect(self._rerun_history)
        self.history_dashboard.source_requested.connect(lambda location, external, nodeid:
            self._open_source_reference(location, external, nodeid=nodeid,
                                        on_return=lambda: self._show_page("history")))
        layout.addWidget(self.history_dashboard, 1)
        return page

    def _config_section(self, title: str, description: str) -> tuple[QFrame, QVBoxLayout]:
        section = QFrame()
        section.setObjectName("ConfigSection")
        layout = QVBoxLayout(section)
        layout.setContentsMargins(t.SPACE_4, t.SPACE_4, t.SPACE_4, t.SPACE_4)
        layout.setSpacing(t.SPACE_2)
        heading = QLabel(title)
        heading.setObjectName("ConfigSectionTitle")
        copy = QLabel(description)
        copy.setObjectName("Muted")
        copy.setWordWrap(True)
        layout.addWidget(heading)
        layout.addWidget(copy)
        return section, layout

    def _build_python_page(self) -> QWidget:
        page, layout = self._page_landing(
            "Python Environment",
            "Configure the Python interpreter used to collect and run tests. "
            "This setting is independent from YAML configuration files.")
        self.python_editor = InterpreterDialog("", "", page, embedded=True)
        self.python_editor.setWindowFlags(Qt.Widget)
        self.python_editor.saved.connect(self._save_python_from_page)
        self.interpreter_config_button = self.python_editor.save_button
        layout.addWidget(self.python_editor, 1)
        return page

    def _build_yaml_page(self) -> QWidget:
        page, layout = self._page_landing(
            "YAML Configuration",
            "Each run has its own editable copy of the configuration.")
        from runner.ui.run_tabs_strip import RunTabBar
        self.configuration_tabs = RunTabBar(page)
        self.configuration_tabs.setObjectName("RunTabs")
        self.configuration_tabs.setExpanding(False)
        self.configuration_tabs.currentChanged.connect(self._select_configuration_run)
        layout.addWidget(self.configuration_tabs)
        self.yaml_empty = EmptyState(
            "mdi.file-cog-outline", "No YAML configuration open",
            "Load a workspace, then select its .yml or .yaml file.",
            action="Choose YAML file…")
        self.yaml_empty.action_clicked.connect(self._choose_yaml_for_page)
        self.workspace_config_button = QPushButton("Choose YAML file…")
        self.workspace_config_button.setVisible(False)
        self.workspace_config_button.setIcon(
            icons.icon("mdi.file-cog-outline", t.TEXT_MUTED))
        self.workspace_config_button.clicked.connect(self._choose_yaml_for_page)

        self.yaml_editor_host = QWidget()
        self.yaml_editor_layout = QVBoxLayout(self.yaml_editor_host)
        self.yaml_editor_layout.setContentsMargins(0, 0, 0, 0)
        self.yaml_stack = QStackedWidget()
        self.yaml_stack.addWidget(self.yaml_empty)
        self.yaml_stack.addWidget(self.yaml_editor_host)
        self.yaml_editor = None
        self._yaml_editor_signature = None
        layout.addWidget(self.yaml_stack, 1)
        return page

    def _select_configuration_run(self, index):
        controller = self.run_tabs
        if controller is not None and 0 <= index < len(controller.entries):
            controller.edit_configuration(controller.entries[index])

    def _open_run_configuration(self):
        if self.run_tabs is not None:
            entry = self.run_tabs.entry_for(self)
            if entry is not None:
                self.run_tabs.edit_configuration(entry)
                return
        self._show_page("yaml")

    def _show_page(self, page: str) -> None:
        if self._run_host is not None:
            if page == "workspace":
                self.run_tabs.show_context(self)
            else:
                self._run_host._show_page(page)
            return
        pages = {
            "workspace": self.workspace_page,
            "profiles": self.profiles_page,
            "history": self.history_page,
            "comparison": self.comparison_page,
            "qualification": self.qualification_page,
            "python": self.python_page,
            "yaml": self.yaml_page,
            "settings": getattr(self, "settings_page", self.workspace_page),
            "console": getattr(self, "console_page", self.workspace_page),
        }
        cible = pages.get(page, self.workspace_page)
        context = self._selected_run_context()
        if page in ("python", "yaml") and context is not self:
            cible = context.python_page if page == "python" else context.yaml_page
            if self.pages.indexOf(cible) < 0:
                self.pages.addWidget(cible)
        if getattr(cible, "detached_window", None):
            active_page = getattr(self, "_page_history", ["workspace"])[-1]
            for key, button in self.nav_buttons.items():
                button.setChecked(key == active_page)
            cible.show_detached()
            return
        navigation_history = getattr(self, "_page_history", ["workspace"])
        if page != navigation_history[-1]:
            navigation_history.append(page)
        self._page_history = navigation_history[-20:]
        self.pages.setCurrentWidget(cible)
        if page == "history":
            self.history_dashboard.refresh()
        elif page == "comparison":
            self.comparison_page.refresh()
        elif page == "qualification":
            self.qualification_page.refresh()
        elif page == "profiles":
            self._refresh_profiles_page()
        elif page == "python":
            context._refresh_python_page()
        elif page == "yaml":
            context._refresh_yaml_page()
        for cle, bouton in self.nav_buttons.items():
            bouton.setChecked(cle == page)
        getattr(self, "_status_host", self.statusBar()).setVisible(page == "workspace")
        if hasattr(self, "preferences"):
            self.preferences.track_buttons()
            self.preferences.record("actions", f"Navigation: {page}")

    def open_about(self) -> None:
        """Fenetre About, une seule a la fois, non modale."""
        hote = self._run_host or self
        dialogue = getattr(hote, "_about_dialog", None)
        if dialogue is not None and isValid(dialogue) and dialogue.isVisible():
            dialogue.raise_()
            dialogue.activateWindow()
            return
        from runner.ui.about_dialog import AboutDialog
        hote._about_dialog = AboutDialog(hote)
        hote._about_dialog.show()

    def open_help(self, topic: str = "") -> bool:
        """F1 et Help : ouvre le guide dans le navigateur, sur la rubrique de
        la page affichee.

        Le guide est un site HTML hors ligne d'un seul fichier (`help_site`),
        reecrit a chaque ouverture avec les valeurs du poste. Un onglet de
        run detache delegue a la fenetre principale.
        """
        from runner.ui import help_site

        hote = self._run_host or self
        if not topic:
            page = getattr(hote, "_page_history", ["workspace"])[-1]
            topic = help_site.topic_for_page(page)
        try:
            chemin = help_site.write_guide(hote, topic)
        except OSError as exc:
            ErrorDialog.show_error(hote, "Could not open the user guide",
                                   f"The guide could not be written: {exc.strerror or exc}")
            return False
        ouvert = QDesktopServices.openUrl(QUrl.fromLocalFile(str(chemin)))
        if hasattr(hote, "preferences"):
            hote.preferences.record("actions", f"User guide opened: {topic} · {chemin}")
        if not ouvert:
            ErrorDialog.show_error(hote, "Could not open the user guide",
                                   "No web browser could open the guide. Open this file manually:",
                                   str(chemin))
        return bool(ouvert)

    def _show_previous_attached_page(self) -> None:
        for page in reversed(getattr(self, "_page_history", ["workspace"])):
            widget = getattr(self, page + "_page", None)
            if widget is not None and not getattr(widget, "detached_window", None):
                self._show_page(page)
                return
        self._show_page("workspace")

    def _open_comparison(self, groups):
        self.comparison_page.set_groups(groups)
        self._show_page("comparison")

    def _refresh_profiles_page(self) -> None:
        context = self.run_tabs.current.context if self.run_tabs else self
        nodeids = list(getattr(context.model, "_by_nodeid", {}))
        config = context.workspace.config_path if context.workspace else ""
        self.profiles_page.set_workspace_context(nodeids, config,
            workspace=context.workspace.path if context.workspace else '',
            complete=getattr(context, '_campaign_collection_complete', bool(nodeids)))
        self.profiles_page.set_preview_readers([reader.name for reader in context._readers_to_run()])

    @Slot(object)
    def _load_execution_profile(self, profile: ExecutionProfile) -> None:
        """Load a validated profile without changing local reader selection."""
        if self._run_host is None and self.run_tabs is not None:
            context = self.run_tabs.profile_target()
            if context is not self:
                context._load_execution_profile(profile)
                return
        if self.service.busy or self._stress_worker is not None:
            ErrorDialog.show_error(self, "Could not open profile",
                                   "Stop the current run before choosing another profile.")
            return
        collecting = self._collector is not None and self._collector.isRunning()
        if collecting or self.workspace is None or getattr(self, "_tree_workspace", None) != self.workspace.path:
            self._pending_execution_profile = profile
            self._show_page("workspace")
            if not collecting:
                self.load_workspace()
                if self._collector is None or not self._collector.isRunning():
                    self._pending_execution_profile = None
            return
        self._open_collected_profile(profile)

    def _open_collected_profile(self, profile: ExecutionProfile) -> None:
        """Open only after collection has supplied the compatibility information."""
        if not profile.sequence and not profile.empty_groups and not profile.tracking.get('sources'):
            ErrorDialog.show_error(
                self, "Profile is not compatible",
                "The campaign has no test occurrence.")
            return
        if self.run_tabs and (profile.configuration_name or profile.configuration_text):
            from hashlib import sha256
            signature = sha256((profile.profile_id + profile.configuration_text).encode("utf-8")).hexdigest()
            if getattr(self, "_configuration_profile", "") != signature:
                if not self.run_tabs.ensure_configuration(self):
                    return
                try:
                    Path(self.workspace.config_path).write_text(profile.configuration_text, encoding="utf-8")
                except OSError as exc:
                    ErrorDialog.show_error(self, "Could not import profile configuration",
                                           "The run configuration could not be written.", str(exc))
                    return
                self.workspace = Workspace.load(self.workspace.path, self.workspace.config_path)
                self._configuration_profile = signature
                from runner.domain.execution import Collection
                self._on_collected(Collection(tuple(self.model._by_nodeid), deepcopy(self._markers_by_nodeid)))
                self._refresh_yaml_page(force=True)
                self.run_tabs.schedule_save()
        # Opening a profile is a new inspection context: a previous verdict
        # filter would hide every pending row in the sequence preview.
        self._clear_status_filter()
        changed = getattr(self, '_displayed_profile', None) != profile
        self._active_execution_profile = profile
        self.run_name_stack.setCurrentWidget(self.run_name_button)
        self.run_name_button.setText(self._pending_run_name or 'Run name (optional)')
        self.run_name_button.setEnabled(True)
        self._show_page("workspace")
        self.status_label.setText(
            f'Profile loaded: {profile.name} · {len(profile.sequence)} steps × '
            f'{profile.execution.repetitions} repetitions')
        self.profile_chip_label.setText(
            f'{profile.name} · {len(profile.sequence)} steps × '
            f'{profile.execution.repetitions} repetitions')
        self.profile_chip.hide()
        if changed:
            self.profile_run_tree.selection = None
            self._profile_selection_timer.stop()
            self._profile_selected_key = None
            self._profile_reports.clear()
            self._profile_live_details.clear()
            self._profile_logs = None
            self._profile_batch_output.clear()
            self._profile_pending_console.clear()
            self.profile_model.configuration_base = getattr(self.workspace, 'settings', {})
            self.profile_model.prepare(profile, self._readers_to_run())
            self._displayed_profile = profile
            self.profile_tree.expandToDepth(1)
            self._size_reader_columns(self.profile_tree, self.profile_model)
        self._refresh_profile_picker()
        self._set_profile_tree_visible(True)
        self._reveal_search_match(self.profile_model.key(0))
        self.run_button.setText("Run profile")
        self.run_button.setToolTip(
            f'Run the ordered sequence from "{profile.name}"')
        self._update_actions()

    def _refresh_python_page(self) -> None:
        self.python_editor.path_field.setText(self._interpreter_override)
        declare = self.workspace.declared_interpreter if self.workspace else ""
        self.python_editor.override_label.setVisible(bool(declare))
        if declare:
            self.python_editor.override_label.setText(
                "The workspace YAML file currently overrides this "
                f"interpreter: {declare}")
        # Le champ edite le reglage global, meme si le YAML impose un autre
        # Python au projet courant. Ne jamais valider le premier avec le
        # resultat du second.
        self.python_editor.show_known_or_check()

    def _save_python_from_page(self, path: str) -> None:
        nouveau = path.strip()
        change = nouveau != self._interpreter_override
        was_unusable = bool(self._unusable_interpreter)
        self._interpreter_override = nouveau
        self.settings.setValue(K_INTERPRETER, nouveau)
        self._refresh_interpreter_alert()
        if (change or was_unusable) and self.workspace is not None and not self.workspace.declared_interpreter:
            self._reload_interpreter_workspace()

    def _reload_interpreter_workspace(self):
        if self._collecting:
            self._recollect_after_interpreter_change = True
        else:
            self.load_workspace()

    def _choose_yaml_for_page(self) -> None:
        if self.workspace is None:
            self._show_page("workspace")
            return
        choisi, _ = QFileDialog.getOpenFileName(
            self, "Choose the workspace configuration", self.workspace.path,
            "YAML files (*.yml *.yaml)")
        if not choisi:
            return
        self._retenir_config(self.workspace.path, choisi)
        self.workspace = Workspace.load(
            self.workspace.path, self._config_retenue(self.workspace.path))
        self._refresh_yaml_page(force=True)
        self._update_actions()

    def _refresh_yaml_page(self, force: bool = False) -> None:
        if self.run_tabs and not self.run_tabs.ensure_configuration(self):
            return
        if (getattr(self, '_configuration_source_updated', False) and not self._collecting
                and not (self._collector is not None and self._collector.isRunning())):
            self._configuration_source_updated = False
            QTimer.singleShot(0, self.load_workspace)
        if self.workspace is None:
            self.yaml_empty.update_text(
                "No workspace loaded",
                "Load a workspace to access its YAML configuration.")
            self.yaml_stack.setCurrentWidget(self.yaml_empty)
            return
        if not self.workspace.config_path:
            self.yaml_empty.update_text(
                "No YAML file selected",
                "Choose the configuration file for this workspace.")
            self.yaml_stack.setCurrentWidget(self.yaml_empty)
            return
        if (self.yaml_editor is not None
                and Path(self.yaml_editor.path) == Path(self.workspace.config_path)):
            self.yaml_editor.refresh_source(sync=False)
            signature = self._yaml_file_signature(self.workspace.config_path)
            if (force or signature != self._yaml_editor_signature) and not self.yaml_editor.has_changes():
                self.yaml_editor.reload()
                self._yaml_editor_signature = signature
            self.yaml_stack.setCurrentWidget(self.yaml_editor_host)
            return

        if self.yaml_editor is not None:
            self.yaml_editor.setParent(None)
            self.yaml_editor.deleteLater()
        from runner.ui.config_dialog import ConfigDialog
        self.yaml_editor = ConfigDialog(
            self.workspace.config_path,
            [reader.name for reader in self.workspace.readers],
            self.yaml_editor_host,
            candidats=[str(path) for path in fichiers_config(self.workspace.path)],
            workspace_path=self.workspace.path,
            embedded=True, interpreter=self._effective_interpreter(),
            configuration_resolver=self._run_configuration_path,
            configuration_sync=self._sync_run_configuration)
        if self.yaml_editor.windowType() != Qt.Widget:
            self.yaml_editor.setWindowFlags(Qt.Widget)
        self.yaml_editor.saved.connect(self._on_yaml_page_saved)
        self.yaml_editor.file_changed.connect(self._on_yaml_page_saved)
        self.yaml_editor_layout.addWidget(self.yaml_editor, 1)
        self._yaml_editor_signature = self._yaml_file_signature(
            self.workspace.config_path)
        self.yaml_stack.setCurrentWidget(self.yaml_editor_host)

    @staticmethod
    def _yaml_file_signature(path: str):
        try:
            info = Path(path).stat()
            return info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def _on_yaml_page_saved(self, path: str) -> None:
        if self.workspace is None:
            return
        self._retenir_config(self.workspace.path, path)
        self.workspace = Workspace.load(
            self.workspace.path, self._config_retenue(self.workspace.path))
        self.load_workspace()

    def _build_command_bar(self) -> QWidget:
        barre = QWidget()
        ligne = QHBoxLayout(barre)
        ligne.setContentsMargins(0, 0, 0, 0)
        ligne.setSpacing(t.SPACE_2)

        self.workspace_combo = QComboBox()
        self.workspace_combo.setEditable(True)
        self.workspace_combo.setInsertPolicy(QComboBox.NoInsert)
        self.workspace_combo.lineEdit().setPlaceholderText("Path to a folder of tests…")
        # Un chemin n'a pas besoin de mille pixels : au-dela, le champ ecrase
        # les actions qui comptent et la barre perd son equilibre.
        self.workspace_combo.setMaximumWidth(560)
        self.workspace_combo.setMinimumWidth(260)
        self.workspace_combo.lineEdit().returnPressed.connect(self.load_workspace)
        self.workspace_combo.editTextChanged.connect(lambda *_: self._update_actions()
            if hasattr(self, 'run_button') else None)

        self.browse_button = QPushButton("Browse…")
        self.browse_button.setObjectName("Ghost")
        self.browse_button.setIcon(icons.icon("mdi.folder-open-outline", t.TEXT_MUTED))
        self.browse_button.clicked.connect(self.browse_workspace)

        self.load_button = QPushButton("Load")
        self.load_button.setToolTip("Collect the tests of this workspace  (Ctrl+R)")
        self.load_button.clicked.connect(self.load_workspace)

        # A cote de Load, avec le workspace : la configuration decrit CE
        # dossier -- ses lecteurs, ses logs, son interpreteur. Sa place est
        # dans le groupe qui parle du workspace, pas dans un menu.
        self.config_button = QPushButton("Config")
        self.config_button.setObjectName("Ghost")
        self.config_button.setIcon(icons.icon("mdi.file-cog-outline", t.TEXT_MUTED))
        self.config_button.setToolTip(
            "Choose or edit this workspace's YAML configuration file")
        self.config_button.clicked.connect(self.open_config_dialog)
        self.config_button.setVisible(False)

        # L'historique parle du workspace lui aussi : ce sont ses runs. Sorti
        # du menu, parce qu'on y va pour comparer au run precedent, ce qui
        # arrive bien plus souvent qu'un detour par la barre de menus.
        self.history_button = QPushButton("History")
        self.history_button.setObjectName("Ghost")
        self.history_button.setIcon(icons.icon("mdi.history", t.TEXT_MUTED))
        self.history_button.setToolTip("Runs already recorded  (Ctrl+H)")
        self.history_button.clicked.connect(self.open_history)
        self.history_button.setVisible(False)

        # A cote de History plutot que dans un menu : c'est le meme geste,
        # juste sur un rapport different -- regarder ce qu'a donne un run deja
        # termine.

        # Les verdicts, dans l'espace vide a droite de cette rangee -- un
        # anneau qui dit la proportion d'un coup d'oeil, le detail par statut
        # juste a cote pour filtrer, comme avant.
        self.compass_ring = CompassRing(diameter=56, thickness=9)
        from runner.ui.result_summary import ResultCounter, RingProgressLabel
        self.compass_pct = RingProgressLabel("—")
        self.compass_pct.setStyleSheet(
            f"color: {t.TEXT}; font-weight: 700; font-size: {t.TEXT_SM + 6}px;")

        self.pills = {
            statut: ResultCounter(statut)
            for statut in (Status.PASSED, Status.FAILED, Status.SKIPPED, Status.ERROR, Status.NOT_RUN)
        }
        for pastille in self.pills.values():
            pastille.filter_clicked.connect(self.filter_by_status)
        self.collection_errors_button = QPushButton()
        self.collection_errors_button.setObjectName('Ghost')
        self.collection_errors_button.setIcon(icons.icon('mdi.alert-outline', t.divergent_color()))
        self.collection_errors_button.clicked.connect(self._show_collection_errors)
        self.collection_errors_button.hide()

        # Cette barre ne parle que du WORKSPACE : ou il est, et ce qui le
        # decrit. Les actions de run ont leur propre rangee, juste en dessous.
        workspace_box = QVBoxLayout()
        workspace_box.setSpacing(2)
        workspace_controls = QHBoxLayout()
        workspace_controls.setContentsMargins(0, 0, 0, 0)
        workspace_controls.setSpacing(t.SPACE_2)
        workspace_controls.addWidget(self.workspace_combo)
        for control in (self.browse_button, self.load_button, self.config_button,
                        self.history_button):
            workspace_controls.addWidget(control)
        workspace_controls.addStretch(1)
        self.reader_controls = QWidget()
        reader_layout = QGridLayout(self.reader_controls)
        # Keep a real gap even when the expanding spacer has no room left.
        reader_layout.setContentsMargins(t.SPACE_6, 0, 0, 0)
        reader_layout.setHorizontalSpacing(t.SPACE_2)
        reader_layout.setVerticalSpacing(2)
        from runner.ui.reader_selector import ReaderAtrField, ReaderSelector
        self.reader_selector = ReaderSelector()
        self.reader_selector.committed.connect(self._save_primary_reader)
        reader_layout.addWidget(QLabel("Reader"), 0, 0)
        reader_layout.addWidget(self.reader_selector, 0, 1)
        # Juste sous le lecteur : l'ATR de la carte qui s'y trouve, ou
        # l'absence de carte -- savoir d'un coup d'oeil sur quoi le run va
        # tourner, sans sortir de l'appli.
        self.reader_atr = ReaderAtrField()
        reader_layout.addWidget(self.reader_atr, 1, 1, 1, 2)
        self.reader_config_button = QPushButton()
        self.reader_config_button.setObjectName("NavigationUtilityIcon")
        self.reader_config_button.setFixedSize(t.CONTROL_SM, t.CONTROL_SM)
        self.reader_config_button.setIcon(icons.icon("mdi.file-cog-outline", t.TEXT_MUTED))
        self.reader_config_button.setToolTip("Open YAML configuration")
        self.reader_config_button.setAccessibleName("Open YAML configuration")
        self.reader_config_button.clicked.connect(self._open_run_configuration)
        reader_layout.addWidget(self.reader_config_button, 0, 2)
        self.reader_controls.hide()
        workspace_box.addLayout(workspace_controls)
        self._pending_run_name = ""
        self.run_name_stack = QStackedWidget()
        self.run_name_stack.setFixedSize(260, 24)
        self.run_name_button = ElidedButton()
        self.run_name_button.setText('Run name (optional)')
        self.run_name_button.setObjectName("Ghost")
        self.run_name_button.setIcon(icons.icon("mdi.pencil-outline", t.TEXT_MUTED))
        self.run_name_button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.run_name_button.setStyleSheet(
            "text-align:left; min-height:24px; max-height:24px; padding:0; border:none;")
        self.run_name_button.setToolTip("Name this run. Leave empty for an automatic run number.")
        self.run_name_edit = QLineEdit()
        self.run_name_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.run_name_edit.setStyleSheet(
            "min-width:0; min-height:22px; max-height:22px; padding:0 4px; font-size:12px;")
        self.run_name_edit.setFixedHeight(24)
        self.run_name_edit.setMaxLength(100)
        self.run_name_edit.setPlaceholderText("Run name (optional)")
        self.run_name_edit.setAccessibleName("Run name (optional)")
        self.run_name_stack.addWidget(self.run_name_button)
        self.run_name_stack.addWidget(self.run_name_edit)
        self.run_name_button.clicked.connect(self._edit_run_name)
        self.run_name_edit.editingFinished.connect(self._save_run_name)
        workspace_box.addWidget(self.run_name_stack)
        ligne.addLayout(workspace_box)
        # A cote du bloc workspace plutot que dans sa premiere rangee : ses deux
        # lignes (lecteur, puis ATR) s'alignent ainsi sur celles du workspace
        # (dossier, puis nom du run) sans allonger la barre.
        ligne.addWidget(self.reader_controls, 0, Qt.AlignTop)
        ligne.addStretch(1)
        ligne.addWidget(self.compass_ring)
        ligne.addWidget(self.compass_pct)
        for pastille in self.pills.values():
            ligne.addWidget(pastille)
        return barre

    def _build_run_bar(self) -> QWidget:
        """Lancer, arreter, rejouer -- sur une rangee a eux.

        Ces boutons vivaient au bout de la barre du workspace, a l'oppose de
        l'arbre : on cochait des tests a gauche, puis on traversait toute la
        fenetre pour les lancer, a chaque fois. Les mettre en tete de cette
        meme barre les rapprochait mais les melangeait au chemin du workspace,
        qui ne se touche qu'une fois par session.

        Une rangee a eux, juste au-dessus de l'arbre, resout les deux : ils
        sont a portee, et on voit du premier coup d'oeil ce qui agit sur le
        run et ce qui decrit le projet.
        """
        barre = QWidget()
        ligne = QHBoxLayout(barre)
        ligne.setContentsMargins(0, 0, 0, 0)
        ligne.setSpacing(t.SPACE_2)

        # Vert et non l'accent bleu : « lancer » et « arreter » sont les deux
        # gestes qu'on cherche sans lire, et vert/rouge est la convention de
        # tous les lanceurs de tests. C'est la seule entorse a la couleur
        # d'accent unique, et elle est deliberee.
        self.run_button = QPushButton("Run tests")
        self.run_button.setObjectName("Run")
        self.run_button.setIcon(icons.icon("mdi.play", t.ON_RUN))
        self.run_button.setToolTip("Run the selected tests  (F5)")
        self.run_button.setCursor(Qt.PointingHandCursor)
        self.run_button.clicked.connect(self.run_selected)

        # Sorti du menu : apres un run rouge, relancer les seuls echecs est
        # l'action suivante une fois sur deux. La chercher dans un menu est
        # un pas de trop.
        self.rerun_button = QPushButton("Re-run failed")
        self.rerun_button.setObjectName("Ghost")
        self.rerun_button.setIcon(icons.icon("mdi.replay", t.TEXT_MUTED))
        self.rerun_button.setToolTip("Re-run failed, errored and not run tests  (F6)")
        self.rerun_button.setCursor(Qt.PointingHandCursor)
        self.rerun_button.clicked.connect(self.rerun_failed)

        self.stop_button = QPushButton("Stop")
        self.stop_button.setObjectName("Danger")
        self.stop_button.setIcon(icons.icon("mdi.stop", t.TEXT_MUTED))
        self.stop_button.setToolTip("Stop the current run  (Esc)")
        self.stop_button.clicked.connect(self.stop_run)
        self.pause_button = QPushButton('Pause')
        self.pause_button.setObjectName('Pause')
        self.pause_button.setIcon(icons.icon('mdi.pause', t.status_color(Status.SKIPPED)))
        self.pause_button.setToolTip('Pause after the current test finishes; its setup, execution and teardown complete normally.')
        self.pause_button.clicked.connect(self._toggle_run_pause)
        self._equalize_launch_buttons()

        self.markers = MarkerFilter()
        self.markers.filter_changed.connect(self._on_marker_filter)
        self.filter_label = MarkerExpressionLabel('')
        self.filter_label.setTextFormat(Qt.PlainText)
        self.filter_label.setMinimumWidth(0)
        self.filter_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.filter_label.hide()
        self.filter_clear = self._quiet('mdi.close', 'Clear the marker filter', self.clear_marker_filter)
        self.filter_clear.setObjectName('MarkerFilterClear')
        self.filter_clear.hide()

        self.profile_chip = QFrame()
        self.profile_chip.setObjectName("ProfileChip")
        profile_layout = QHBoxLayout(self.profile_chip)
        profile_layout.setContentsMargins(t.SPACE_2, 0, t.SPACE_1, 0)
        profile_layout.setSpacing(t.SPACE_1)
        self.profile_chip_label = QLabel()
        self.profile_chip_label.setObjectName("ProfileChipLabel")
        self.clear_profile_button = QPushButton()
        self.clear_profile_button.setObjectName("NavigationUtilityIcon")
        self.clear_profile_button.setFixedSize(t.CONTROL_SM, t.CONTROL_SM)
        self.clear_profile_button.setIcon(icons.icon("mdi.close", t.TEXT_MUTED))
        self.clear_profile_button.setToolTip("Unload execution profile")
        self.clear_profile_button.clicked.connect(self._clear_execution_profile)
        profile_layout.addWidget(self.profile_chip_label)
        profile_layout.addWidget(self.clear_profile_button)
        self.profile_chip.hide()

        # Run et Pause partagent UNE case : on change la page affichee, on ne
        # montre/cache plus deux boutons. Montrer Pause puis cacher Run laissait
        # Windows peindre une image intermediaire ou les deux s'empilaient :
        # Pause apparaissait une ligne plus bas et poussait Stop, puis revenait.
        self.launch_stack = QStackedWidget()
        self.launch_stack.addWidget(self.run_button)
        self.launch_stack.addWidget(self.pause_button)
        self.launch_stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        ligne.addWidget(self.launch_stack)
        ligne.addWidget(self.stop_button)
        ligne.addWidget(self.profile_chip)
        ligne.addWidget(self.rerun_button)
        self.view_failures_button = QPushButton("View failures")
        self.view_failures_button.setObjectName("Primary")
        self.view_failures_button.clicked.connect(self._view_run_failures)
        self.view_failures_button.hide()
        self.view_failures_button.setToolTip("Go to the next failed test")
        ligne.addWidget(self.view_failures_button)
        self.view_differences_button = QPushButton("View differences")
        self.view_differences_button.setToolTip(
            "Go to the next test where the readers disagree")
        self.view_differences_button.clicked.connect(self._view_run_differences)
        self.view_differences_button.hide()
        ligne.addWidget(self.view_differences_button)
        # Separe visuellement les actions de leur cible materielle, tout en
        # gardant l'ensemble sur une seule rangee compacte.
        from PySide6.QtWidgets import QSpacerItem
        ligne.addItem(QSpacerItem(t.SPACE_6, 0))
        ligne.addWidget(self.readers_bar)
        ligne.addStretch(1)
        return barre

    def _build_left(self) -> QWidget:
        panneau = QWidget(self.split)
        colonne = QVBoxLayout(panneau)
        colonne.setContentsMargins(0, 0, 0, 0)
        colonne.setSpacing(t.SPACE_2)

        self.tree_view_switch = TreeModeHeader()
        switch_layout = QHBoxLayout(self.tree_view_switch)
        switch_layout.setContentsMargins(0, 0, 0, 0)
        self.profile_tree_button = QPushButton('Profiles')
        self.classic_tree_button = QPushButton('All tests')
        for button in (self.classic_tree_button, self.profile_tree_button):
            button.setCheckable(True)
            switch_layout.addWidget(button)
        self.classic_tree_button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.profile_tree_button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.profile_picker = ProfilePicker()
        self.profile_picker.setMinimumWidth(0)
        self.profile_picker.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        picker_policy = self.profile_picker.sizePolicy()
        picker_policy.setRetainSizeWhenHidden(True)
        self.profile_picker.setSizePolicy(picker_policy)
        self.profile_picker.setPlaceholderText('Choose profile…')
        self.profile_picker.opening.connect(self._refresh_profile_picker)
        self.profile_picker.activated.connect(self._choose_header_profile)
        switch_layout.addWidget(self.profile_picker, 1)
        self.profile_picker.hide()
        self.profile_tree_button.clicked.connect(self._open_profile_view)
        self.classic_tree_button.clicked.connect(lambda: self._set_profile_tree_visible(False))
        self.tree_view_switch.hide()

        outils = QHBoxLayout()
        outils.setSpacing(t.SPACE_2)

        self.search = SearchBar()
        self.search.query_changed.connect(self._on_search)
        self.search.next_match.connect(lambda: self._goto_match(1))
        self.search.previous_match.connect(lambda: self._goto_match(-1))
        self.search.scope_changed.connect(self._on_search_scope_changed)

        self.select_all_button = self._quiet("mdi.checkbox-multiple-marked-outline",
                                             "Select all  (Ctrl+A)",
                                             lambda: self._visible_test_tree().model().set_all_checked(True))
        self.select_none_button = self._quiet("mdi.checkbox-multiple-blank-outline",
                                              "Clear selection  (Ctrl+Shift+A)",
                                              lambda: self._visible_test_tree().model().set_all_checked(False))
        self.expand_button = self._quiet("mdi.unfold-more-horizontal", "Expand all",
                                         lambda: self._visible_test_tree().expandAll())
        self.collapse_button = self._quiet("mdi.unfold-less-horizontal", "Collapse all",
                                           lambda: self._visible_test_tree().collapseAll())

        outils.addWidget(self.search, 1)
        # Controllers group the tree tools after adding their own actions.
        outils.addSpacing(t.SPACE_2)
        outils.addWidget(self.select_all_button)
        outils.addWidget(self.select_none_button)
        outils.addSpacing(t.SPACE_3)
        outils.addWidget(self.expand_button)
        outils.addWidget(self.collapse_button)

        # Chercher et cocher n'ont aucun sens tant qu'aucun test n'est charge :
        # des controles actifs sur du vide laissent croire a une panne.
        self.tree_toolbar = QWidget()
        self.tree_toolbar.setLayout(outils)
        toolbar_policy = self.tree_toolbar.sizePolicy()
        toolbar_policy.setRetainSizeWhenHidden(True)
        self.tree_toolbar.setSizePolicy(toolbar_policy)
        self.tree_toolbar.setVisible(False)
        colonne.addWidget(self.tree_toolbar)
        from runner.ui.campaign_sync import CampaignNotice
        self.campaign_notice = CampaignNotice(panneau)
        colonne.addWidget(self.campaign_notice)

        # Resultats de la recherche "In failures" : un extrait par test
        # touche, plutot que de forcer a naviguer un par un avec Entree pour
        # savoir ce qu'on va trouver avant d'y sauter.
        self.failure_results = QListWidget()
        self.failure_results.setObjectName("Failures")
        self.failure_results.setVisible(False)
        self.failure_results.setMaximumHeight(180)
        self.failure_results.itemClicked.connect(self._sur_resultat_echec_clique)
        colonne.addWidget(self.failure_results)

        self.tree = QTreeView()
        self.tree.setHeader(ReaderHeaderView(Qt.Horizontal, self.tree))
        self.tree.setModel(self.model)
        self.tree.setItemDelegate(DivergenceDelegate(self.tree))
        self.tree.setUniformRowHeights(True)
        self.tree.setAllColumnsShowFocus(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setHeaderHidden(False)
        self.tree.clicked.connect(self._on_tree_clicked)
        # Au clavier aussi : parcourir l'arbre aux fleches doit mettre a jour
        # la fiche, sinon la souris devient obligatoire pour lire un echec.
        self.tree.selectionModel().currentRowChanged.connect(self._on_tree_current)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu_contextuel_arbre)

        entete = self.tree.header()
        entete.setStretchLastSection(False)
        entete.setSectionResizeMode(QHeaderView.Interactive)
        entete.setMinimumSectionSize(48)
        entete.resizeSection(0, 420)
        from runner.ui.tree_columns import NameColumnFitter, TreeColumnLayout
        self.tree_column_fitter = NameColumnFitter(self.tree)
        self.tree_columns = TreeColumnLayout(
            self.tree, self.settings, self.tree_column_fitter,
            lambda section: self._default_column_width(self.tree, self.model, section))
        entete.setContextMenuPolicy(Qt.CustomContextMenu)
        entete.customContextMenuRequested.connect(self._menu_entete_arbre)

        self.tree_empty = EmptyState(
            "mdi.folder-search-outline",
            "No workspace loaded",
            "Choose the folder that holds your tests. Everything pytest can "
            "collect there shows up as a tree.",
            action="Browse for a folder…",
            raccourci="Ctrl+O",
        )
        self.tree_empty.action_clicked.connect(self.browse_workspace)

        self.left_stack = QStackedWidget()
        self.left_stack.addWidget(self.tree_empty)
        self.left_stack.addWidget(self.tree)
        self.profile_model = LiveProfileModel(self)
        self.profile_tree = QTreeView()
        self.profile_tree.setProperty('profileYamlReadOnly', True)
        self.profile_tree.setHeader(ReaderHeaderView(Qt.Horizontal, self.profile_tree))
        self.profile_tree.setModel(self.profile_model)
        from runner.ui.profile_group_delegate import ProfileGroupDelegate
        self.profile_tree.setItemDelegate(ProfileGroupDelegate(self.profile_tree))
        self.profile_tree.setProperty('variableRowHeights', True)
        self.profile_tree.setUniformRowHeights(False)
        self.profile_tree.setAnimated(False)
        self.profile_tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.profile_tree.header().setStretchLastSection(False)
        self.profile_tree.header().setSectionResizeMode(QHeaderView.Interactive)
        self.profile_tree.header().setMinimumSectionSize(48)
        self.profile_tree.header().resizeSection(0, 420)
        from runner.ui.tree_columns import NameColumnFitter
        self.profile_tree_column_fitter = NameColumnFitter(self.profile_tree)
        self.profile_tree.selectionModel().currentRowChanged.connect(self._select_profile_execution)
        self.left_stack.addWidget(self.profile_tree)
        self.tree_view_switch.attach(self.tree.header())
        colonne.addWidget(self.left_stack, 1)

        # Active markers share the existing selection line, without another row.
        pied = QHBoxLayout()
        pied.setContentsMargins(0, 0, 0, 0)
        pied.setSpacing(t.SPACE_2)

        self.selection_label = QLabel("")
        self.selection_label.setObjectName("Faint")

        pied.addWidget(self.selection_label)
        pied.addWidget(self.filter_label, 1)
        pied.addWidget(self.filter_clear)
        self.selection_footer = QWidget()
        self.selection_footer.setLayout(pied)
        footer_policy = self.selection_footer.sizePolicy()
        footer_policy.setRetainSizeWhenHidden(True)
        self.selection_footer.setSizePolicy(footer_policy)
        colonne.addWidget(self.selection_footer)
        return panneau

    def _quiet(self, glyph: str, infobulle: str, slot) -> QPushButton:
        bouton = QPushButton()
        bouton.setObjectName("Icon")
        bouton.setIcon(icons.icon(glyph, t.TEXT_MUTED))
        bouton.setToolTip(infobulle)
        bouton.setAccessibleName(infobulle)
        bouton.clicked.connect(slot)
        return bouton

    def _build_right(self) -> QWidget:
        panel = QWidget(self.split)
        self.results = ResultsPanel(panel)
        self.results.reader_selected.connect(self._on_reader_selected)
        self.results.test_chosen.connect(self._goto_test)
        self.results_stack = QStackedWidget(panel)
        self.results_stack.addWidget(self.results)
        self.profile_result_page = QWidget(self.results_stack)
        layout = QVBoxLayout(self.profile_result_page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.profile_selection_label = QLabel('Select an execution to inspect its result.')
        self.profile_selection_label.setWordWrap(False)
        self.profile_selection_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.profile_results = ResultsPanel(self.profile_result_page)
        self.profile_selection_label.setObjectName('Faint')
        self.profile_results.detail.layout().insertWidget(0, self.profile_selection_label)
        for result_panel in (self.results, self.profile_results):
            result_panel.detail.source_requested.connect(lambda location, external, p=result_panel:
                self._open_source_reference(location, external, panel=p))
        self.profile_results.detail.execution_view = True
        layout.addWidget(self.profile_results, 1)
        self.results_stack.addWidget(self.profile_result_page)
        self._profile_reports = {}
        self._profile_live_details = {}
        self._profile_logs = None
        self._profile_selected_key = None
        self._profile_selection_timer = QTimer(self)
        self._profile_selection_timer.setSingleShot(True)
        self._profile_selection_timer.setInterval(50)
        self._profile_selection_timer.timeout.connect(self._refresh_profile_selection)
        self._profile_batch_output = {}
        self._profile_pending_console = {}
        self._profile_console_timer = QTimer(self)
        self._profile_console_timer.setSingleShot(True)
        self._profile_console_timer.setInterval(50)
        self._profile_console_timer.timeout.connect(self._flush_profile_console)
        self._profile_counts_timer = QTimer(self)
        self._profile_counts_timer.setSingleShot(True)
        self._profile_counts_timer.setInterval(50)
        self._profile_counts_timer.timeout.connect(self._rafraichir_compteurs)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.addWidget(self.results_stack, 1)
        self.profile_selection_label.hide()
        return panel

    def _open_source_reference(self, location, external=False, *, workspace="", nodeid="",
                               panel=None, on_return=None) -> bool:
        """Navigate using the trace's project, never a coincidentally named file."""
        from runner.domain.trace_locations import SourceNavigationError, resolve_location
        from runner.domain.source import MAX_BYTES
        from runner.ui.external_editor import open_external
        host = self._run_host or self
        preferences = getattr(host, "preferences", None)
        root = location.workspace or workspace
        if not root and not location.context_required and self.workspace is not None:
            root = self.workspace.path
        if panel is not None:
            nodeid = nodeid or panel.detail._nodeid
            if (not nodeid and panel.detail.stack.currentIndex() == panel.detail.PAGE_STRESS
                    and panel.detail._dernier_stress is not None):
                nodeid = panel.detail._dernier_stress[0]
        try:
            path = resolve_location(location, root, nodeid)
            contexts = [self]
            if host.run_tabs is not None:
                contexts.extend(entry.context for entry in host.run_tabs.entries if entry.context is not self)
                if panel is None:
                    active = host.run_tabs.current.context
                    contexts = [active] + [ctx for ctx in contexts if ctx is not active]
            if not root:
                known = [ctx for ctx in contexts if ctx.workspace is not None
                         and path.is_relative_to(Path(ctx.workspace.path).resolve())]
                if known:
                    root = max(known, key=lambda ctx: len(Path(ctx.workspace.path).parts)).workspace.path
            context = next((ctx for ctx in contexts if ctx.workspace is not None and root
                            and Path(ctx.workspace.path).resolve() == Path(root).resolve()), None)
            if context is not self:
                panel = None
            if context is not None and panel is None:
                panel = context.profile_results if context.profile_tree_button.isChecked() else context.results
            inside = bool(root and path.is_relative_to(Path(root).resolve()))
            dependency = any(part.lower() in (".venv", "venv", "site-packages", "dist-packages")
                             for part in path.parts)
            supported = (path.suffix.lower() in (".py", ".pyw") and path.stat().st_size <= MAX_BYTES)
            if not external and context is not None and inside and not dependency and supported:
                if not panel.source.open_location(path, location.line, location.column,
                                                  on_return or (lambda: panel.show_tab(0))):
                    raise SourceNavigationError(panel.source.status_label.text()
                                                or "Could not open the source file.")
                if context.service.busy or panel is context.profile_results:
                    panel.source.set_editable(False)
                    panel.source.edit_button.setEnabled(False)
                if host.run_tabs is not None:
                    host.run_tabs.show_context(context)
                else:
                    context._show_page("workspace")
                context.results_stack.setCurrentWidget(context.profile_result_page
                    if panel is context.profile_results else context.results)
                panel.show_tab(ONGLET_SOURCE)
                panel.source.editor.setFocus()
                return True
            if context is not None:
                for result_panel in (context.results, context.profile_results):
                    source = result_panel.source
                    if source.path() is not None and source.path().resolve() == path and not source.save():
                        raise SourceNavigationError(source.status_label.text())
            editor = open_external(location, path, root, preferences.values if preferences else {})
            self.status_label.setText(f"Opened in {editor}: {path.name}:{location.line}")
            if preferences is not None:
                preferences.context_record(self, "actions", f"Opened in {editor}: {path}:{location.line}:{location.column}")
            return True
        except (SourceNavigationError, OSError, ValueError) as exc:
            if preferences is not None:
                preferences.context_record(self, "errors", f"Source navigation failed: {exc}")
            ErrorDialog.show_error(self, "Could not open source", str(exc))
            return False

    def _on_profile_output(self, position, count, attempt, reader, text):
        positions = self.profile_run_tree.positions(position, count)
        active = self._profile_batch_output.get(reader)
        if active is None or active[:2] != (positions, attempt):
            active = (positions, attempt, [])
            self._profile_batch_output[reader] = active
        active[2].append(text)
        selected = self.profile_model.locations.get(self._profile_selected_key)
        if selected and selected[1] == attempt and selected[0] in positions:
            self._profile_pending_console.setdefault(reader, []).append(text)
            if not self._profile_console_timer.isActive():
                self._profile_console_timer.start()

    def _flush_profile_console(self):
        for reader, chunks in self._profile_pending_console.items():
            self.profile_results.append_output(reader, ''.join(chunks))
        self._profile_pending_console.clear()

    def _set_profile_tree_visible(self, visible: bool) -> None:
        self.profile_tree_button.setChecked(visible)
        self.classic_tree_button.setChecked(not visible)
        self.left_stack.setCurrentWidget(self.profile_tree if visible else self.tree)
        self.results_stack.setCurrentWidget(self.profile_result_page if visible else self.results)
        self.profile_selection_label.setVisible(visible and getattr(self.profile_model, 'repetitions', 1) > 1)
        self.tree_toolbar.setVisible(bool(self.model._by_nodeid))
        for control in (self.select_all_button, self.select_none_button):
            control.setEnabled(not self.service.busy)
        self.markers.setEnabled(not visible)
        self.selection_footer.setVisible(True)
        self.failure_results.hide()
        self.tree_view_switch.attach(self.profile_tree.header() if visible else self.tree.header())
        self.profile_run_tree.selection_changed()
        self.tree_view_switch.setVisible(self.workspace is not None or bool(self.model._by_nodeid))
        self.profile_picker.setVisible(visible)
        self.profile_chip.hide()
        self.run_button.setText('Run profile' if visible else 'Run tests')
        self._equalize_launch_buttons()
        self.run_name_button.setText(self._pending_run_name or 'Run name (optional)')
        self.run_name_button.setEnabled(not self.service.busy and self._stress_worker is None)
        name_policy = self.run_name_stack.sizePolicy()
        name_policy.setRetainSizeWhenHidden(True)
        self.run_name_stack.setSizePolicy(name_policy)
        self.run_name_stack.setVisible(True)
        # Consume pending typing in the destination view without a delayed jump.
        self.search._typing_timer.stop()
        self._on_search(self.search.field.text(), reveal=False)
        self._apply_status_filter()
        if hasattr(self, 'campaign_sync'):
            self.campaign_sync.refresh()
        if hasattr(self, 'act_run'):
            self._update_actions()

    def _refresh_profile_picker(self):
        if not hasattr(self, 'profiles_page') or self.service.busy:
            return
        profiles = self.profiles_page.store.list()
        active = self._active_execution_profile
        if active and all(p.profile_id != active.profile_id for p in profiles):
            profiles.insert(0, active)
        self.profile_picker.blockSignals(True)
        self.profile_picker.clear()
        chosen = -1
        for profile in profiles:
            missing = sum(nodeid not in self.model._by_nodeid for nodeid in profile.sequence)
            available = bool(profile.sequence or profile.empty_groups or profile.tracking.get('sources'))
            from runner.domain.campaign_sync import compare
            plan = compare(profile, self.model._by_nodeid, self.workspace.path if self.workspace else '',
                           complete=getattr(self, '_campaign_collection_complete', bool(self.model._by_nodeid)))
            suffix = ' — Needs attention' if missing else ' — Update available' if plan.additions else ''
            self.profile_picker.addItem(profile.name + suffix, profile)
            row = self.profile_picker.count() - 1
            # Jamais `model().item(row)` : PySide garde l'enveloppe Python
            # de ce QStandardItem attachee au modele, et `clear()` ci-dessus
            # le detruit cote C++ sans prevenir PySide. Un QEvent alloue
            # ensuite a la meme adresse etait pris pour cet element : segfault
            # natif intermittent en basculant Tests / Profiles. Les roles de
            # donnees ne creent aucune enveloppe.
            if not available:
                self.profile_picker.setItemData(row, 0, _STANDARD_ITEM_FLAGS_ROLE)
            self.profile_picker.setItemData(
                row, plan.problem or (plan.summary if plan.changed else
                     f'{len(profile.sequence)} steps × {profile.execution.repetitions} repetitions'),
                Qt.ToolTipRole)
            if active and active.profile_id == profile.profile_id:
                chosen = row
        self.profile_picker.setCurrentIndex(chosen)
        self.profile_picker.blockSignals(False)
        if hasattr(self, 'campaign_sync'):
            self.campaign_sync.refresh()

    def _profile_picker_enabled(self, row: int) -> bool:
        model = self.profile_picker.model()
        return bool(model.flags(model.index(row, 0)) & Qt.ItemIsEnabled)

    def _choose_header_profile(self, index):
        profile = self.profile_picker.itemData(index)
        if profile is not None:
            self._load_execution_profile(profile)

    def _open_profile_view(self):
        self._refresh_profile_picker()
        if (self._active_execution_profile is not None
                and getattr(self, '_displayed_profile', None) is None
                and not self.service.busy):
            self._load_execution_profile(self._active_execution_profile)
            return
        if self._active_execution_profile is None and not self.service.busy:
            indices = list(range(self.profile_picker.count()))
            indices.sort(key=lambda i: any(n not in self.model._by_nodeid for n in self.profile_picker.itemData(i).sequence))
            for index in indices:
                if self._profile_picker_enabled(index):
                    self._choose_header_profile(index)
                    return
            self.profile_selection_label.setText('No compatible profile. Create or edit one in Execution Profiles.')
        self._set_profile_tree_visible(True)

    def _on_profile_preparing(self, position, attempt, reader) -> None:
        position = self.profile_run_tree.position(position)
        self.profile_model.set_preparing(position, reader)

    def _on_profile_execution(self, position, attempt, reader, nodeid, status) -> None:
        position = self.profile_run_tree.position(position)
        self.profile_model.clear_preparing(reader)
        self.profile_run_tree.start_occurrence(position, reader)
        states = getattr(self, '_profile_count_statuses', None)
        if states is not None:
            key = (position, attempt, reader)
            previous = states.get(key)
            terminal = tuple(s for s in Status if s.is_final)
            if key not in states and attempt > 0:
                self._profile_execution_total += 1
            if previous in terminal:
                self._profile_verdict_counts[previous] -= 1
            if status in terminal:
                self._profile_verdict_counts[status] += 1
            states[key] = status
        self.profile_model.apply_execution(position, attempt, reader, nodeid, status)
        self._update_profile_status_filter(self.profile_model.key(position, attempt))
        self._refresh_live_counts()
        if states is not None and not self._profile_counts_timer.isActive():
            self._profile_counts_timer.start()
        if self._profile_selected_key == self.profile_model.key(position, attempt):
            self._profile_selection_timer.start()
        elif self.profile_run_tree.group.isValid():
            self._profile_selection_timer.start()

    def _on_profile_batch_report(self, position, count, attempt, report) -> None:
        self.profile_model.clear_preparing(report.reader.index)
        positions = self.profile_run_tree.positions(position, count)
        reasons = {}
        for current in positions:
            key = self.profile_model.key(current, attempt)
            self._profile_reports[(key, report.reader.index)] = report
            if key in self.profile_model.locations:
                nodeid = self.profile_model.locations[key][2]
                if nodeid in report.not_run:
                    reasons[key] = report.not_run[nodeid]
                if nodeid in report.durations:
                    self.profile_model.set_duration(key, report.reader.index, report.durations[nodeid])
            if self._profile_logs is not None and key in self.profile_model.locations:
                nodeid = self.profile_model.locations[key][2]
                status = self.profile_model.statuses_for_nodeid(key).get(report.reader.index, Status.PENDING)
                executed = status.is_executed
                self._profile_logs.capture(key, nodeid, report.reader, executed)
        previous = {key[0]: value for key, value in self.profile_model._not_run.items()
                    if key[1] == report.reader.index}
        previous.update(reasons)
        self.profile_model.set_not_run(report.reader.index, previous)
        if self._profile_selected_key:
            selected_position, selected_attempt, _ = self.profile_model.locations[self._profile_selected_key]
            if selected_attempt == attempt and selected_position in positions:
                self._profile_selection_timer.start()
        self._profile_batch_output.pop(report.reader.index, None)

    def _on_profile_test_detail(self, position, attempt, reader, detail):
        position = self.profile_run_tree.position(position)
        self.profile_run_tree.start_occurrence(position, reader)
        key = self.profile_model.key(position, attempt)
        data = self._profile_live_details.setdefault((key, reader), {'records': {}})
        data['records'][detail['phase']] = dict(detail)
        if self._profile_selected_key == key:
            self.profile_results.set_test_detail(reader, detail)
        elif self.profile_run_tree.group.isValid():
            self._profile_selection_timer.start()

    def _on_profile_test_duration(self, position, attempt, reader, nodeid, seconds):
        position = self.profile_run_tree.position(position)
        self.profile_run_tree.start_occurrence(position, reader)
        key = self.profile_model.key(position, attempt)
        self.profile_model.set_duration(key, reader, seconds)
        data = self._profile_live_details.setdefault((key, reader), {'records': {}})
        data['duration'] = seconds
        if self._profile_selected_key == key:
            self.profile_results.set_test_duration(reader, nodeid, seconds)
        elif self.profile_run_tree.group.isValid():
            self._profile_selection_timer.start()

    def _select_profile_execution(self, index, previous=None) -> None:
        if not index.isValid():
            return
        key = index.internalPointer().node.nodeid
        if key not in self.profile_model.locations:
            self._profile_selected_key = None
            self.profile_selection_label.setText(str(index.siblingAtColumn(0).data()))
            self.profile_run_tree.show_group(index)
            return
        from PySide6.QtCore import QPersistentModelIndex
        self.profile_run_tree.group = QPersistentModelIndex()
        self._profile_selected_key = key
        self._refresh_profile_selection()

    def _refresh_profile_selection(self) -> None:
        key = self._profile_selected_key
        if key not in self.profile_model.locations:
            self.profile_run_tree.refresh_group()
            return
        self._profile_console_timer.stop()
        self._profile_pending_console.clear()
        position, attempt, nodeid = self.profile_model.locations[key]
        size = self.profile_model.sequence_length
        suffix = f' · Retry {attempt}' if attempt else ''
        self.profile_selection_label.setVisible(self.profile_model.repetitions > 1 or attempt > 0
                                               or self.profile_model.nodeid_counts[nodeid] > 1)
        self.profile_selection_label.setText(
            f'Repetition {position // size + 1}/{self.profile_model.repetitions} · '
            f'Step {position % size + 1}/{size} · Execution {position + 1}{suffix}')
        self.profile_results.set_readers(self.profile_model.readers)
        self.profile_results.output.clear()
        self.profile_results.set_log_root(
            self._profile_logs.root if self._profile_logs is not None
            else self.workspace.log_root if self.workspace else None)
        self.profile_results.set_log_files(
            self._profile_logs.for_execution(key, self.profile_model.readers)
            if self._profile_logs is not None else {})
        self.profile_results._comparison_context = self.profile_selection_label.text()
        self.profile_results.show_test(nodeid, self.profile_model.statuses_for_nodeid(key),
                                       self.workspace.path if self.workspace else '')
        if hasattr(self, 'disabled_tests'):
            self.disabled_tests.show_details(nodeid, self.profile_results)
        self.profile_results.source.edit_button.setEnabled(False)
        self.profile_results.source.edit_button.setToolTip('Switch to All tests to edit the source.')
        readers = self.profile_model.readers or (Reader('', 0),)
        for reader in readers:
            report = self._profile_reports.get((key, reader.index))
            if report is not None:
                self.profile_results.set_report(report)
                self.profile_results.output.set_text(reader.index, report.output,
                                                     'Pytest batch for this attempt')
            else:
                active = self._profile_batch_output.get(reader.index)
                text = ''.join(active[2]) if active and active[1] == attempt and position in active[0] else ''
                self.profile_results.output.set_text(reader.index, text, 'Live pytest batch for this attempt')
                data = self._profile_live_details.get((key, reader.index), {})
                for detail in data.get('records', {}).values():
                    self.profile_results.set_test_detail(reader.index, detail)
                if 'duration' in data:
                    self.profile_results.set_test_duration(reader.index, nodeid, data['duration'])
        self.profile_run_tree.show_origins([key])

    def _build_status_bar(self) -> None:
        """L'avancement vit en bas, pas en haut.

        Un bandeau de compteurs en haut occupe de la hauteur en permanence pour
        une information qui n'existe que pendant et apres un run. La barre
        d'etat est faite pour ca, et c'est la que l'oeil la cherche.
        """
        barre = self.statusBar()
        self._run_status_bar = barre

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedWidth(180)
        self.progress.setVisible(False)

        # Le pouls qui dit "ca tourne EN CE MOMENT" -- cache et arrete des
        # que `_set_status_idle()` reprend la main.
        self.live_dot = LiveDot()

        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("Muted")

        # Le texte et le pouls vivent DANS un badge -- pas juste cote a cote
        # sur le fond nu de la barre d'etat. Sans fond propre, seul le texte
        # colore distinguait un run en cours du repos ; ici c'est toute une
        # forme qui apparait.
        self.live_chip = QWidget()
        # Meme piege que le badge de statut : sans cet attribut, le style
        # natif Windows ignore silencieusement le fond/lisere poses par
        # `setStyleSheet()` sur un QWidget nu.
        self.live_chip.setAttribute(Qt.WA_StyledBackground, True)
        puce = QHBoxLayout(self.live_chip)
        puce.setContentsMargins(t.SPACE_2, t.SPACE_1, t.SPACE_3, t.SPACE_1)
        puce.setSpacing(t.SPACE_2)
        puce.addWidget(self.live_dot)
        puce.addWidget(self.status_label)

        self.elapsed_label = QLabel("")
        self.elapsed_label.setObjectName("Faint")

        # A gauche des verdicts : ce qui reste n'est pas un resultat.
        self.remaining_pill = RemainingPill()

        self.profile_progress_label = ProfileProgressLabel()
        self.profile_progress_label.hide()
        status_widgets = ((self.live_chip, 0), (self.progress, 0),
                          (self.profile_progress_label, 1), (self.elapsed_label, 0))
        for widget, stretch in status_widgets:
            barre.addWidget(widget, stretch)
        self._status_permanent_index = len(status_widgets)
        barre.addPermanentWidget(QLabel(""))
        barre.addPermanentWidget(self.remaining_pill)

    def statusBar(self):
        # A run keeps its footer when moved into the shared or detached host.
        return getattr(self, "_run_status_bar", None) or super().statusBar()

    def _build_menus(self) -> None:
        """Menus et raccourcis. Chaque action frequente en a un, visible ici."""
        # Le theme se loge dans le coin de la barre de menus : tout en haut a
        # droite, seul, loin des boutons de run. Un QMenuBar accepte un widget
        # a cet endroit, ce qui evite de lui inventer une barre a lui.
        self.theme_button = QPushButton()
        self.theme_button.setObjectName("Icon")
        self.theme_button.setCursor(Qt.PointingHandCursor)
        self.theme_button.clicked.connect(self.toggle_theme)
        self.menuBar().setCornerWidget(self.theme_button, Qt.TopRightCorner)
        self.theme_button.setToolTip("Switch theme")

        fichier = self.menuBar().addMenu("&File")
        self._action(fichier, "Open workspace…", QKeySequence.Open, self.browse_workspace,
                     "mdi.folder-open-outline")
        self._action(fichier, "Reload tests", "Ctrl+R", self.load_workspace,
                     "mdi.refresh")
        fichier.addSeparator()
        self.act_config = self._action(
            fichier, "Edit the workspace configuration…", None,
            self.open_config_dialog, "mdi.file-cog-outline")
        self._action(fichier, "Test Python interpreter…", None,
                     self.open_interpreter_dialog, "mdi.language-python")
        fichier.addSeparator()
        self._action(fichier, "Quit", QKeySequence.Quit, self.close, "mdi.exit-to-app")

        executer = self.menuBar().addMenu("&Run")
        self.act_run = self._action(executer, "Run selected tests", "F5",
                                    self.run_selected, "mdi.play")
        self.act_rerun = self._action(executer, "Re-run failed", "F6",
                                      self.rerun_failed, "mdi.replay")
        self.act_stop = self._action(executer, "Stop", "Esc", self.stop_run, "mdi.stop")
        executer.addSeparator()
        self._action(executer, "Run history…", "Ctrl+H",
                     self.open_history, "mdi.history")

        selection = self.menuBar().addMenu("&Select")
        self.act_markers = self._action(
            selection, "Filter by marker…", "Ctrl+M",
            self._open_markers, "mdi.tag-multiple-outline")
        selection.addSeparator()
        self._action(selection, "All", QKeySequence.SelectAll,
                     lambda: self._selected_run_context()._visible_test_tree().model().set_all_checked(True))
        self._action(selection, "None", "Ctrl+Shift+A",
                     lambda: self._selected_run_context()._visible_test_tree().model().set_all_checked(False))
        selection.addSeparator()
        self.act_diverge = self._action(
            selection, "Only where readers disagree", "Ctrl+D",
            self.select_divergent, "mdi.call-split")

        vue = self.menuBar().addMenu("&View")
        self._action(vue, "Find a test", QKeySequence.Find,
                     lambda: self._selected_run_context().search.field.setFocus(), "mdi.magnify")
        vue.addSeparator()
        # Les trois vues du panneau de droite, au clavier : c'est le geste le
        # plus repete d'un depouillement de run.
        self._action(vue, "Test detail", "Ctrl+1",
                     lambda: self._selected_run_context()._visible_results().show_tab(ONGLET_DETAIL),
                     "mdi.text-box-search-outline")
        self._action(vue, "Source", "Ctrl+2",
                     lambda: self._selected_run_context()._visible_results().show_tab(ONGLET_SOURCE),
                     "mdi.file-code-outline")
        self._action(vue, "Raw output", "Ctrl+3",
                     lambda: self._selected_run_context()._visible_results().show_tab(ONGLET_OUTPUT), "mdi.console")
        self._action(vue, "Logs", "Ctrl+4",
                     lambda: self._selected_run_context()._visible_results().show_tab(ONGLET_LOGS),
                     "mdi.file-document-outline")
        vue.addSeparator()
        self._action(vue, "Compare readers side by side", "Ctrl+Shift+D",
                     self._toggle_compare, "mdi.view-split-vertical")

        aide = self.menuBar().addMenu("&Help")
        self.act_help = self._action(aide, "Pytest Runner help", "F1",
                                     self.open_help, "mdi.help-circle-outline")

        # La navigation principale remplace la barre de menus. Les QAction
        # restent rattachees a la fenetre afin de conserver tous les
        # raccourcis clavier et les comportements existants.
        self.menuBar().hide()

    def _action(self, menu, texte: str, raccourci, slot, glyph: str = ""):
        action = menu.addAction(texte)
        if glyph:
            action.setIcon(icons.icon(glyph, t.TEXT_MUTED))
        if raccourci:
            if self._run_host is not None:
                # The host owns global shortcuts. Hidden context windows must
                # not register another F5/Ctrl+F in the same native window.
                action._run_shortcut = QKeySequence(raccourci)
            else:
                action.setShortcut(raccourci)
            # Le raccourci est deja affiche par le menu ; l'infobulle sert aux
            # boutons qui declenchent la meme action.
            action.setToolTip(f"{texte}  ({QKeySequence(raccourci).toString()})")
        def invoke():
            if getattr(slot, "__name__", "") == "stop_run" and text_input_has_focus():
                # Esc abandonne la saisie en cours ; seul le bouton Stop
                # arrete un run pendant qu'on tape.
                return
            context = self.run_tabs.current.context if self.run_tabs else self
            if (self._run_host is None and self.run_tabs and self.run_tabs.active
                    and getattr(slot, "__name__", "") == "stop_run"):
                context = self.run_tabs.active.context
            if (self._run_host is None and context is not self
                    and getattr(slot, "__self__", None) is self
                    and getattr(slot, "__name__", "") != "close"):
                getattr(context, slot.__name__)()
            else:
                slot()
        action.triggered.connect(invoke)
        self.addAction(action)
        return action

    def _selected_run_context(self):
        if self._run_host is None and self.run_tabs:
            return self.run_tabs.current.context
        return self

    def _effective_interpreter(self) -> str:
        """Interpreteur a utiliser : workspace declare > reglage global > defaut.

        Jamais `sys.executable` tel quel : une fois l'interface empaquetee par
        PyInstaller, cette valeur serait l'exe de l'interface elle-meme. Le
        lancer en sous-processus rouvrirait une copie de l'interface au lieu de
        pytest -- une nouvelle fenetre apparait, sans le moindre arbre puisque
        aucune collecte n'a jamais eu lieu, et rien ne dit pourquoi.
        `interpreter_mod.default()` cherche a la place un vrai Python sur le
        PATH quand l'application est figee.
        """
        if self.workspace is not None and self.workspace.declared_interpreter:
            return self.workspace.declared_interpreter
        if self._interpreter_override:
            return self._interpreter_override
        if self.workspace is not None:
            return self.workspace.interpreter
        return interpreter_mod.default()

    def _require_interpreter(self) -> str:
        """L'interpreteur resolu, ou chaine vide apres avoir explique pourquoi.

        Une chaine vide passee telle quelle a `subprocess` donne une erreur
        illisible (`FileNotFoundError: ''`) ; ici l'utilisateur sait tout de
        suite ou aller la configurer.
        """
        chemin = self._effective_interpreter()
        if chemin and chemin == self._unusable_interpreter:
            self._set_interpreter_alert('Python interpreter not usable. Check Python Environment before running tests.')
            return ''
        if chemin:
            return chemin
        self._set_interpreter_alert(
            "No Python test interpreter is available. Configure one before "
            "loading or running tests.")
        return ""

    def _set_interpreter_alert(self, message: str = "") -> None:
        self.interpreter_alert_label.setText(message)
        self.interpreter_alert.setVisible(bool(message))

    def _on_interpreter_probed(self, info) -> None:
        if info.path != self._effective_interpreter():
            return
        self._unusable_interpreter = '' if info.usable else info.path
        if info.usable:
            self._set_interpreter_alert()
            return
        detail = info.error or "pytest is not installed in this environment."
        self._set_interpreter_alert(
            f"The configured test interpreter is unavailable: {detail}")

    @Slot()
    def open_interpreter_dialog(self) -> None:
        declare = self.workspace.declared_interpreter if self.workspace else ""
        dialogue = InterpreterDialog(self._interpreter_override, declare, self)
        if dialogue.exec() != InterpreterDialog.Accepted:
            return

        nouveau = dialogue.interpreter_path()
        if nouveau != self._interpreter_override:
            self._interpreter_override = nouveau
            self.settings.setValue(K_INTERPRETER, nouveau)
            # Un changement d'interpreteur invalide tout ce que l'arbre montrait
            # jusqu'ici : les nodeids collectes ailleurs peuvent ne plus exister.
            if self.workspace is not None and not self.workspace.declared_interpreter:
                self._reload_interpreter_workspace()
        self._refresh_interpreter_alert()

    def _refresh_interpreter_alert(self) -> None:
        if self.workspace is None:
            self._set_interpreter_alert()
            return
        chemin = self._effective_interpreter()
        if not chemin:
            self._require_interpreter()
            return
        info = interpreter_mod.cached_probe(chemin)
        if info is not None:
            self._on_interpreter_probed(info)

    @Slot()
    def open_history(self) -> None:
        """Affiche les runs passes dans la page integree de la fenetre."""
        self._show_page("history")


    @Slot(object)
    def _rerun_history(self, group) -> None:
        """Recharge au besoin le workspace, puis rejoue le lancement choisi."""
        if self._run_host is None and self.run_tabs:
            context = self.run_tabs.profile_target()
            if context is not self:
                context._rerun_history(group)
                return
        if self.service.busy:
            self.status_label.setText("A run is already in progress")
            return
        self._show_page("workspace")
        self._pending_history_run = group
        courant = self.workspace.path if self.workspace else ""
        if courant and Path(courant) == Path(group.workspace):
            self._launch_pending_history_run()
            return
        self.workspace_combo.setCurrentText(group.workspace)
        self.load_workspace()

    def _launch_pending_history_run(self) -> None:
        group = self._pending_history_run
        if group is None or self.workspace is None:
            return
        if Path(self.workspace.path) != Path(group.workspace):
            return

        disponibles = set(self.model.nodeids())
        nodeids = [nodeid for nodeid in group.nodeids if nodeid in disponibles]
        if not nodeids:
            self._pending_history_run = None
            ErrorDialog.show_error(
                self, "Could not re-run history",
                "None of the tests from this run exists in the current collection.")
            return

        declares = self.workspace.readers
        demandes = set(group.reader_names)
        trouves = {reader.name for reader in declares if reader.name in demandes}
        if demandes and declares and not trouves:
            self._pending_history_run = None
            ErrorDialog.show_error(
                self, "Could not re-run history",
                "None of the readers from this run is declared by the workspace.",
                "Recorded: " + ", ".join(sorted(demandes)))
            return

        if len(declares) > 1 and demandes:
            self.readers_bar.select_names(declares, trouves)
        self._pending_history_run = None
        self._start(nodeids)

    @Slot()
    def open_config_dialog(self) -> None:
        """Ouvre le fichier de configuration du workspace charge.

        Recharge la collecte apres un enregistrement : le fichier decide de
        l'interpreteur, des lecteurs et du chemin des logs. Garder a l'ecran un
        arbre collecte avec les reglages d'avant ferait travailler sur des
        informations perimees sans que rien ne le signale.
        """
        from runner.ui.config_dialog import ConfigDialog

        if self.workspace is None:
            ErrorDialog.show_error(
                self, "No configuration file",
                "Load a workspace before choosing its configuration file.", "")
            return

        avant = (self.workspace.config_path, self.workspace.readers,
                 self.workspace.log_root, self.workspace.declared_interpreter,
                 self.workspace.reader_mode)

        racine = self.workspace.path
        if not self.workspace.config_path:
            choisi, _ = QFileDialog.getOpenFileName(
                self, "Choose the workspace configuration", racine,
                "YAML files (*.yml *.yaml)")
            if not choisi:
                return
            self._retenir_config(racine, choisi)
            self.workspace = Workspace.load(racine, self._config_retenue(racine))

        dialogue = ConfigDialog(
            self.workspace.config_path,
            [r.name for r in self.workspace.readers], self,
            candidats=[str(c) for c in fichiers_config(racine)],
            workspace_path=racine, interpreter=self._effective_interpreter(),
            configuration_resolver=self._run_configuration_path,
            configuration_sync=self._sync_run_configuration)
        dialogue.exec()

        # Le fichier qu'on vient d'editer devient CELUI du workspace : avoir
        # choisi dans la liste ne servirait a rien si le prochain chargement
        # reprenait la detection automatique.
        self._retenir_config(racine, str(dialogue.path))
        self.workspace = Workspace.load(racine, self._config_retenue(racine))

        apres = (self.workspace.config_path, self.workspace.readers,
                 self.workspace.log_root, self.workspace.declared_interpreter,
                 self.workspace.reader_mode)
        if avant != apres:
            self.load_workspace()
        else:
            self._refresh_interpreter_alert()

    @Slot()
    def toggle_theme(self) -> None:
        """Passe de sombre a clair, et retient le choix."""
        self.request_theme("light" if t.is_dark() else "dark")

    def request_theme(self, nom: str) -> None:
        """Paint feedback before starting the native Qt style update."""
        if not hasattr(self, "preferences"):
            self.apply_theme(nom)
            return
        self.preferences.settings_panel.notice.setText("Updating appearance…")
        if not hasattr(self, "_appearance_notice"):
            self._appearance_notice = QLabel("Updating appearance…", self.centralWidget())
            self._appearance_notice.setObjectName("AppearanceNotice")
            self._theme_preview_timer = QTimer(self)
            self._theme_preview_timer.setSingleShot(True)
            self._theme_preview_timer.timeout.connect(
                lambda: self._finish_theme_request(self._requested_theme))
        self._requested_theme = nom
        self._appearance_notice.adjustSize()
        self._appearance_notice.move(
            max(0, self.centralWidget().width() - self._appearance_notice.width() - 16), 12)
        self._appearance_notice.show()
        self._appearance_notice.raise_()
        self._appearance_notice.repaint()
        self.page_theme_button.setToolTip("Updating appearance…")
        self.page_theme_button.setEnabled(False)
        self.theme_button.setEnabled(False)
        self.repaint()
        self._theme_preview_timer.start(20)

    def _finish_theme_request(self, nom: str) -> None:
        if not self.preferences.active:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.apply_theme(nom)
        finally:
            QApplication.restoreOverrideCursor()
            self.page_theme_button.setEnabled(True)
            self.theme_button.setEnabled(True)
            self._appearance_notice.hide()
            self.page_theme_button.setToolTip("Switch theme")
            self.preferences.settings_panel.notice.setText("Theme updated")

    def apply_theme(self, nom: str) -> None:
        """Change de palette a chaud et repeint tout ce qui ne suit pas seul.

        La feuille de style globale se regenere entierement : tout ce qui lit
        un jeton au moment de l'appel suit sans rien faire. Restent les
        couleurs figees a la construction -- icones deja teintees, formats de
        coloration, pastilles dont la teinte depend d'une donnee -- que les
        `restyle()` ci-dessous rejouent.

        La feuille se pose sur la fenetre, pas sur `QApplication` : Qt ne
        repolit alors que ses propres descendants -- tous les dialogues de
        l'appli en font partie, construits avec elle pour parent -- plutot que
        la totalite des widgets vivants au niveau de l'application. Verifie
        pixel pour pixel contre l'ancienne portee (aucun ecart hors bruit
        d'antialiasing) et mesure : plus de deux fois plus rapide sur une
        fenetre bien remplie, l'ecart que "gros lag" decrivait.
        """
        t.set_theme(nom)
        self.settings.setValue(K_THEME, t.current_theme())
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            # QSettings already buffers writes; disk I/O must not delay a preview.
            if hasattr(self, "preferences"):
                self.preferences.apply_font()
            else:
                self.setStyleSheet(theme.app_stylesheet())
            self._restyle()
            if hasattr(self, "preferences"):
                self.preferences.theme_changed()
        finally:
            self.setUpdatesEnabled(updates_enabled)

    def _restyle_controls(self) -> None:
        """Refresh this run's control colours without visiting other runs."""
        self.run_name_button.setIcon(icons.icon("mdi.pencil-outline", t.TEXT_MUTED))
        soleil = t.is_dark()
        self.theme_button.setIcon(icons.icon(
            "mdi.weather-sunny" if soleil else "mdi.weather-night", t.TEXT_MUTED))
        self.theme_button.setToolTip(
            "Switch to the light theme" if soleil else "Switch to the dark theme")
        self.page_theme_button.setIcon(
            icons.icon("mdi.theme-light-dark", t.TEXT_MUTED))
        self.about_button.setIcon(icons.icon("mdi.information-outline", t.TEXT_MUTED))
        for cle, glyph in (
                ("workspace", "mdi.play-circle-outline"),
                ("profiles", "mdi.playlist-edit"),
                ("history", "mdi.history"),
                ("qualification", "mdi.clipboard-check-outline"),
                ("comparison", "mdi.table-search"),
                ("python", "mdi.language-python"),
                ("settings", "mdi.cog-outline"),
                ("console", "mdi.console"),
                ("help", "mdi.help-circle-outline"),
                ("yaml", "mdi.file-cog-outline")):
            self.nav_buttons[cle].setIcon(icons.icon(glyph, t.TEXT_MUTED))
        # Ni une icone teintee ni un StatusPill : juste un label dont la
        # couleur ne vient pas de la feuille globale, a rejouer a la main.
        self.compass_pct.setStyleSheet(
            f"color: {t.TEXT}; font-weight: 700; font-size: {t.TEXT_SM + 6}px;")

        for glyphe, bouton in (
                ("mdi.folder-open-outline", self.browse_button),
                ("mdi.file-cog-outline", self.config_button),
                ("mdi.history", self.history_button),
                ("mdi.replay", self.rerun_button),
                ("mdi.stop", self.stop_button)):
            bouton.setIcon(icons.icon(glyphe, t.TEXT_MUTED))
        self.run_button.setIcon(icons.icon("mdi.play", t.ON_RUN))
        self._style_pause_button()
        self._equalize_launch_buttons()

        for glyphe, bouton in (
                ("mdi.checkbox-multiple-marked-outline", self.select_all_button),
                ("mdi.checkbox-multiple-blank-outline", self.select_none_button),
                ("mdi.unfold-more-horizontal", self.expand_button),
                ("mdi.unfold-less-horizontal", self.collapse_button)):
            bouton.setIcon(icons.icon(glyphe, t.TEXT_MUTED))

        self.filter_clear.setIcon(icons.icon("mdi.close", t.TEXT_MUTED))
        if hasattr(self, 'tree_tools'):
            self.tree_tools.restyle()

    def _restyle(self) -> None:
        """Rejoue les couleurs qui ne viennent pas de la feuille globale."""
        self._restyle_controls()
        if self._run_host is None and self.run_tabs:
            for entry in self.run_tabs.entries:
                if entry.context is not self:
                    entry.context._restyle_controls()
                    entry.context._show_active_filter()
                    entry.context.model.layoutChanged.emit()

        # Balayage plutot qu'une liste tenue a la main : c'est en oubliant un
        # widget de cette liste qu'on laisse un ilot de l'ancien theme, et
        # l'oubli ne se voit que sur un ecran precis, dans un etat precis. Les
        # Les conteneurs exposent un rejeu local pour que le balayage ne
        # recolore pas plusieurs fois leurs descendants.
        from PySide6.QtWidgets import QWidget

        for enfant in self.findChildren(QWidget):
            # Containers normally propagate restyle() to children. The full
            # window sweep already visits them, so repaint each widget once.
            rejouer = getattr(enfant, "_restyle_local", None) or getattr(enfant, "restyle", None)
            if callable(rejouer):
                rejouer()

        self._show_active_filter()

        # L'arbre redessine ses icones de statut a la demande : il suffit de
        # lui dire que tout a change.
        self.model.layoutChanged.emit()

        contexts = [self]
        if self._run_host is None and self.run_tabs:
            contexts.extend(entry.context for entry in self.run_tabs.entries if entry.context is not self)
        for context in contexts:
            if hasattr(context, 'disabled_tests'):
                context.disabled_tests.restyle()

    def _connect_service(self) -> None:
        self.service.started.connect(self._on_run_started)
        self.service.line.connect(self.results.append_output)
        self.service.outcome.connect(self._on_outcome)
        self.service.duration.connect(self._on_test_duration)
        self.service.progress.connect(self._on_progress)
        self.service.reader_finished.connect(self.results.set_report)
        self.service.reader_finished.connect(self._merge_reader_durations)
        self.service.finished.connect(self._on_run_finished)
        self.service.pause_changed.connect(self._on_pause_changed)

    def _on_test_duration(self, reader_index: int, nodeid: str, seconds: float) -> None:
        self.model.set_duration(nodeid, reader_index, seconds)
        self.results.set_test_duration(reader_index, nodeid, seconds)

    def _merge_reader_durations(self, rapport) -> None:
        self.model.merge_durations(rapport.reader.index, rapport.durations)

    def _on_reader_execution_report(self, report):
        self.model.set_not_run(report.reader.index, report.not_run)

    # =====================================================================
    # Workspace
    # =====================================================================

    @Slot()
    def browse_workspace(self) -> None:
        depart = self.workspace_combo.currentText() or str(Path.home())
        chemin = QFileDialog.getExistingDirectory(self, "Choose a workspace", depart)
        if chemin:
            self.workspace_combo.setCurrentText(chemin)
            self.load_workspace()

    @Slot()
    def load_workspace(self) -> None:
        if self.run_tabs and self.run_tabs.is_locked(self):
            self.status_label.setText("This run is locked. Create a new run to change its workspace.")
            return
        chemin = self.workspace_combo.currentText().strip()
        if not chemin:
            self.browse_workspace()
            return
        if not Path(chemin).is_dir():
            # Le champ doit continuer a nommer le projet reellement charge.
            # Garder l'arbre avec le chemin invalide autorisait un autre run
            # que celui que l'utilisateur croyait lancer.
            self.workspace_combo.setCurrentText(self.workspace.path if self.workspace else '')
            self._pending_history_run = None
            self._pending_execution_profile = None
            message = 'That path is not a folder.'
            if self.workspace is not None:
                message += ' The current workspace is kept.'
            ErrorDialog.show_error(self, "Cannot load", message, chemin)
            self._update_actions()
            return
        if self._collecting or (self._collector is not None and self._collector.isRunning()):
            return

        self.workspace = Workspace.load(chemin, self._config_retenue(chemin))
        if self.run_tabs and not self.run_tabs.ensure_configuration(self):
            return
        self._configuration_source_updated = False
        self._remember_workspace(chemin)

        # Une nouvelle collecte doit pouvoir reessayer apres une installation
        # de pytest ou une reparation externe du meme environnement.
        self._unusable_interpreter = ''
        python = self._require_interpreter()
        if not python:
            return

        self._campaign_collection_complete = False
        if hasattr(self, 'campaign_sync'):
            self.campaign_sync.refresh()
        self.status_label.setText("Collecting tests…")
        self.load_button.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)  # indetermine : la duree est inconnue

        self._collector = CollectWorker(
            self.workspace.path, python,
            self.run_tabs.configuration_env(self, self.workspace.env) if self.run_tabs else self.workspace.env,
            self, timeout=timeout_seconds(self, "collection_timeout"))
        self._collecting = True
        self._collector._interpreter_timeout = timeout_seconds(self, 'interpreter_timeout')
        if hasattr(self._collector, 'interpreter_checked'):
            self._collector.interpreter_checked.connect(self._on_interpreter_probed)
        self._collector.collected.connect(self._on_collected)
        getattr(self._collector, "diagnostic_failed", self._collector.failed).connect(self._on_collect_failed)
        if hasattr(self._collector, 'finished'):
            self._collector.finished.connect(self._finish_collection)
        self._collector.start()
        self._update_actions()
        self._refresh_primary_reader()

    @Slot(object)
    def _on_collected(self, collection) -> None:
        if self._recollect_after_interpreter_change:
            return
        if self.run_tabs and not self.run_tabs.ensure_configuration(self):
            return
        if self.workspace is not None:
            self.workspace_combo.setCurrentText(self.workspace.path)
        notice = getattr(self, '_inline_notice', None)
        if notice is not None:
            notice.hide_notice()
        environment = (self.workspace.path, self.workspace.config_path,
                       deepcopy(self.workspace.settings), self._effective_interpreter()) if self.workspace else None
        previous_environment = getattr(self, "_collected_environment", None)
        if previous_environment is not None and previous_environment != environment and self.run_tabs:
            self.run_tabs.environment_changed(self)
        self._collected_environment = environment
        same_workspace = getattr(self, "_tree_workspace", None) == (
            self.workspace.path if self.workspace else "")
        lecteurs = self.workspace.readers if self.workspace else ()
        same_readers = same_workspace and tuple(lecteurs) == self.model.readers
        current = self.tree.currentIndex().siblingAtColumn(0)
        current_nodeid = current.data(NODEID_ROLE) if current.isValid() else ""
        profile_visible = same_workspace and self.profile_tree_button.isChecked()
        current_path = next((path for index, path in self._tree_paths()
                             if index == current), None) if same_workspace else None
        checked = self.model.checked_nodeids() if same_workspace else None
        statuses = {nodeid: dict(row.statuses) for nodeid, row in
                    self.model._by_nodeid.items()} if same_readers else {}
        retained = self.model._retained if same_readers else None
        expanded = self._expanded_tree_paths() if same_workspace else None
        scroll = (self.tree.horizontalScrollBar().value(),
                  self.tree.verticalScrollBar().value())
        selection = self.tree.selectionModel()
        signals_blocked = selection.blockSignals(True)
        if not same_workspace:
            self._run_collection_errors = {}
            self._active_execution_profile = None
            self._displayed_profile = None
            self._profile_selected_key = None
            self.profile_model.set_tree([])
            self._set_profile_tree_visible(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.load_button.setEnabled(True)

        nodeids = list(collection.nodeids)
        self._markers_by_nodeid = dict(collection.markers)
        self.markers.set_markers(collection.marker_list())
        self._show_active_filter()

        if not same_workspace:
            self._clear_status_filter()
            self.remaining_pill.setVisible(False)
        if not same_workspace:
            self.model.set_disabled_tests({})
        broken = getattr(collection, "broken_files", {}) or {}
        self._collection_errors = deepcopy(broken)
        self._campaign_collection_complete = not bool(broken)
        self.model.set_tree(add_broken_files(
            collapse_single_class(build_tree(nodeids)),
            {path: f"{item['location']}\n{item['message']}" for path, item in broken.items()}))
        if broken:
            self._record_broken_files(broken)
        if hasattr(self, 'disabled_tests'):
            self.disabled_tests.refresh()
        self._stress_counts = None
        self._stress_previous_counts = None
        self.stress_progress.hide()
        self.run_header.set_repeat_context(False)
        self._refresh_profile_picker()
        self.tree_view_switch.setVisible(self.workspace is not None)
        self._tree_workspace = self.workspace.path if self.workspace else ""
        if self._selected_run_context() is self:
            self._refresh_profiles_page()
        lecteurs = self.workspace.readers if self.workspace else ()
        # Les colonnes montrent TOUS les lecteurs declares, y compris ceux
        # qu'on vient de decocher : les faire disparaitre effacerait de l'ecran
        # les resultats qu'ils portaient au run precedent. Decocher restreint
        # le prochain run, cela ne cache rien.
        self.model.set_readers(lecteurs)
        if not same_readers:
            self.results.set_readers(lecteurs)
            self.readers_bar.set_readers(
                lecteurs,
                sequential=bool(self.workspace)
                and self.workspace.reader_mode == MODE_SEQUENTIEL)
        else:
            self.readers_bar.set_sequential(
                bool(self.workspace) and self.workspace.reader_mode == MODE_SEQUENTIEL)
        self.results.set_log_root(self.workspace.log_root if self.workspace else None)
        if not same_readers:
            self._size_reader_columns()
        if checked is not None:
            self.model.set_checked_nodeids(checked)
        for nodeid, reader_statuses in statuses.items():
            for reader_index, status in reader_statuses.items():
                self.model.apply_outcome(nodeid, status, reader_index)
        if hasattr(self, 'tree_results'):
            self.tree_results.collected(same_workspace, retained)
        if same_workspace and not profile_visible:
            self._on_search(self.search.field.text(), reveal=False)
            self._apply_status_filter()

        if not nodeids:
            self.tree_empty.update_text(
                "No tests collected",
                "pytest found no test in this folder. Check that the files are "
                "named test_*.py and that the interpreter has pytest installed.")
            self.left_stack.setCurrentWidget(self.tree_empty)
        else:
            self.left_stack.setCurrentWidget(self.tree)
            if expanded is None:
                self.tree.expandToDepth(1)
            else:
                self._restore_tree_paths(expanded)
        self.tree_toolbar.setVisible(bool(nodeids))
        if profile_visible:
            self.left_stack.setCurrentWidget(self.profile_tree)
        restored = QModelIndex()
        if current_path is not None:
            restored = (self.model.index_for_nodeid(current_nodeid) if current_nodeid else
                        next((index for index, path in self._tree_paths()
                              if path == current_path), QModelIndex()))
            self.tree.setCurrentIndex(restored)
        selection.blockSignals(signals_blocked)
        if current_path is not None and not self.profile_tree_button.isChecked():
            if not restored.isValid():
                self.results._nodeid = ""
                self.results.detail.clear()
                self.results.source.save()
                self.results.source.clear()
                self.results.logs.clear()
            elif not same_readers:
                self._select_test(restored)
        if same_workspace:
            self.tree.doItemsLayout()
            self.tree.horizontalScrollBar().setValue(scroll[0])
            self.tree.verticalScrollBar().setValue(scroll[1])

        nom = Path(self.workspace.path).name if self.workspace else ""
        details = f"{len(nodeids)} tests"
        if lecteurs:
            details += f" · {len(lecteurs)} readers"
        if broken:
            details += (f" · {len(broken)} file{'s' if len(broken) != 1 else ''}"
                        " could not be collected")
        self.status_label.setText(f"{nom} — {details}")
        self.setWindowTitle(f"{WINDOW_TITLE} — {nom}" if nom else WINDOW_TITLE)
        self._collecting = False
        self._update_actions()
        self._refresh_collection_warning()
        pending_profile = getattr(self, "_pending_execution_profile", None)
        if pending_profile is not None:
            self._pending_execution_profile = None
            # The collection signal can arrive just before its worker exits.
            # Open against the completed model without starting a second collection.
            QTimer.singleShot(0, lambda: self._open_collected_profile(pending_profile))
        if self._pending_history_run is not None:
            QTimer.singleShot(0, self._launch_pending_history_run)

    def _record_broken_files(self, broken: dict) -> None:
        """Les fichiers ecartes par la collecte vont dans Console > Errors.

        Pas de fenetre : les autres tests sont la et utilisables. La ligne
        rouge dans l'arbre et la barre d'etat suffisent a le signaler.
        """
        preferences = (getattr(self, "preferences", None)
                       or getattr(self._run_host, "preferences", None))
        if preferences is None:
            return
        sections = [f"{item['location']}\n{item['body']}" for item in broken.values()]
        preferences.context_record(
            self, "errors",
            f"{len(broken)} file(s) could not be collected; other tests remain available\n\n"
            + "\n\n".join(sections))

    def _tree_paths(self, parent=QModelIndex(), path=()):
        model = self.tree.model()
        for row in range(model.rowCount(parent)):
            index = model.index(row, 0, parent)
            key = path + (str(index.data(Qt.DisplayRole)),)
            yield index, key
            yield from self._tree_paths(index, key)

    def _expanded_tree_paths(self):
        return {path for index, path in self._tree_paths() if self.tree.isExpanded(index)}

    def _restore_tree_paths(self, expanded):
        for index, path in self._tree_paths():
            self.tree.setExpanded(index, path in expanded)

    @Slot(object)
    def _on_collect_failed(self, failure) -> None:
        if self._recollect_after_interpreter_change:
            return
        from runner.domain.diagnostics import CollectionError
        from runner.domain.interpreter import InterpreterUnavailable
        interpreter_problem = isinstance(failure, InterpreterUnavailable)
        title = 'Python interpreter not usable' if interpreter_problem else 'Collection failed'
        self._collecting = False
        self._campaign_collection_complete = False
        self._collection_errors = {} if interpreter_problem else {'__collection__': {
            'location': self.workspace.path if self.workspace else '',
            'message': str(failure), 'body': getattr(failure, 'details', str(failure))}}
        if hasattr(self, 'campaign_sync'):
            self.campaign_sync.refresh()
        if self._selected_run_context() is self:
            self._refresh_profiles_page()
        message = str(failure) or "Unknown error"
        details = failure.details if isinstance(failure, CollectionError) else message
        headline = failure.headline if isinstance(failure, CollectionError) else message
        self._pending_history_run = None
        self._pending_execution_profile = None
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.load_button.setEnabled(True)
        self.status_label.setText(title)
        failed_workspace = self.workspace.path if self.workspace else ""
        if getattr(self, "_tree_workspace", "") != failed_workspace:
            # L'arbre montre encore les tests du workspace precedent alors que
            # `self.workspace` designe deja le nouveau : Run lancait ces anciens
            # nodeids dans un autre dossier. Sans collecte valide, rien a lancer.
            self._tree_workspace = ""
            self._collected_environment = None
            self._active_execution_profile = None
            self._displayed_profile = None
            self._profile_selected_key = None
            self.profile_model.set_tree([])
            self._set_profile_tree_visible(False)
            self._markers_by_nodeid = {}
            self.markers.set_markers([])
            self._clear_status_filter()
            self.model.set_tree([])

        preferences = (getattr(self, "preferences", None)
                       or getattr(self._run_host, "preferences", None))
        if preferences is not None:
            preferences.context_record(self, "errors", title + '\n' + details)
            if isinstance(failure, CollectionError):
                for name, text in (("stdout", failure.stdout), ("stderr", failure.stderr)):
                    if text.strip():
                        preferences.context_record(self, "output", f"Collection {name}:\n{text}")
        ErrorDialog.show_diagnostics(
            self, title, details,
            preferences.show_errors if preferences is not None else None,
            summary=headline, workspace=getattr(failure, "workspace", "") or
                (self.workspace.path if self.workspace else ""))
        self._update_actions()
        self._refresh_collection_warning()

    def _finish_collection(self):
        if self.sender() is not self._collector:
            return
        if self._recollect_after_interpreter_change or getattr(self, '_configuration_source_updated', False):
            self._recollect_after_interpreter_change = False
            self._configuration_source_updated = False
            self._collecting = False
            self.load_workspace()
        else:
            self._update_actions()

    def _workspace_ready(self) -> bool:
        if self.workspace is None:
            return False
        if self._collecting or (self._collector is not None and self._collector.isRunning()):
            return False
        text = self.workspace_combo.currentText().strip()
        if not text:
            return False
        try:
            # Pas de resolve()/stat() dans ce chemin appele a chaque frappe :
            # un workspace reseau ne doit pas bloquer les actions de l'UI.
            return (getattr(self, '_tree_workspace', '') == self.workspace.path
                    and os.path.normcase(os.path.abspath(text))
                    == os.path.normcase(os.path.abspath(self.workspace.path)))
        except (OSError, ValueError):
            return False

    def _refresh_collection_warning(self) -> None:
        from runner.domain.collection_state import summary
        errors = self._run_collection_errors or self._collection_errors
        text = summary(errors)
        self.collection_errors_button.setProperty('fullLabel', text)
        self.collection_errors_button.setText('' if self.run_header._dense else text)
        self.collection_errors_button.setToolTip('Show collection errors. These files were not executed.')
        self.collection_errors_button.setVisible(bool(errors))
        self.compass_ring.set_collection_warning(text)

    def _show_collection_errors(self) -> None:
        from runner.domain.collection_state import details, summary
        errors = self._run_collection_errors or self._collection_errors
        ErrorDialog.show_diagnostics(self, 'Collection incomplete', details(errors),
            summary=summary(errors), workspace=self.workspace.path if self.workspace else '')

    def _size_reader_columns(self, tree=None, model=None) -> None:
        """Chaque colonne de lecteur prend la largeur de son titre, UNE fois.

        La largeur initiale est calculee ici, puis ajustable a la souris,
        au lieu d'etre confiee a
        `ResizeToContents`. Ce mode reclame a Qt de re-mesurer chaque ligne de
        la colonne a chaque `dataChanged` -- donc a chaque test qui se termine.
        Mesure sur une suite de 2000 tests : 291 ms par resultat contre 22 ms
        une fois la largeur figee, soit treize fois plus lent. Le fil de
        l'interface saturait, les resultats n'apparaissaient plus au fur et a
        mesure mais par paquets, et tout semblait fige entre deux.

        Le titre reste la reference pour ne pas retomber sur des noms tronques
        (`smo11Secur`) : ce sont eux qui distinguent une colonne de l'autre.
        """
        tree = tree if tree is not None else self.tree
        model = model if model is not None else self.model
        if tree is self.tree and getattr(self, "tree_columns", None) is not None:
            # Arbre principal : les largeurs reglees a la souris sont retenues
            # par colonne et reprises ici (voir `TreeColumnLayout`).
            self.tree_columns.size_columns()
            return
        if tree is self.profile_tree and getattr(self, 'profile_tree_columns', None) is not None:
            self.profile_tree_columns.size_columns()
            return
        entete = tree.header()
        for colonne in range(1, model.columnCount()):
            entete.setSectionResizeMode(colonne, QHeaderView.Interactive)
            entete.resizeSection(colonne, self._default_column_width(tree, model, colonne))

    def _default_column_width(self, tree, model, colonne: int) -> int:
        entete = tree.header()
        badge = getattr(entete, "badge_width", None)
        largeur_badge = badge(colonne) if badge else None
        if largeur_badge is not None:
            # Le badge du lecteur, et juste de quoi respirer autour : le
            # badge est court (sauf lecteur unique, qui garde son nom).
            return max(largeur_badge + t.SPACE_4, 40)
        titre = model.headerData(colonne, Qt.Horizontal, Qt.DisplayRole) or ""
        # De quoi loger le titre, sa marge de section, et l'icone de statut.
        return max(entete.fontMetrics().horizontalAdvance(str(titre)) + t.SPACE_8, 72)

    def _menu_entete_arbre(self, point) -> None:
        """Clic droit sur l'en-tete : afficher Duration, remettre les largeurs."""
        menu = QMenu(self)
        self._ajouter_actions_colonnes(menu)
        menu.exec(self._visible_test_tree().header().mapToGlobal(point))

    def _ajouter_actions_colonnes(self, menu) -> None:
        duree = menu.addAction("Show Duration column")
        duree.setCheckable(True)
        columns = self.profile_tree_columns if self.profile_tree_button.isChecked() else self.tree_columns
        duree.setChecked(columns.duration_visible)
        duree.toggled.connect(self.set_duration_column_visible)
        self._ajouter_modes_duree(menu)
        menu.addAction("Reset column widths", columns.reset)

    def _ajouter_modes_duree(self, menu) -> None:
        """Ce que montre Duration avec plusieurs lecteurs : un sous-menu."""
        from PySide6.QtGui import QActionGroup

        # Parent explicite : sous PySide6, le QMenu rendu par addMenu("...")
        # appartient a Python et disparait avec cette fonction -- le menu de
        # l'en-tete s'ouvrait ensuite avec un sous-menu deja detruit.
        sous_menu = QMenu("Duration shows", menu)
        menu.addMenu(sous_menu)
        model = self._visible_test_tree().model()
        columns = self.profile_tree_columns if self.profile_tree_button.isChecked() else self.tree_columns
        lecteurs = model.readers
        sous_menu.setEnabled(len(lecteurs) > 1 and columns.duration_visible)
        if len(lecteurs) < 2:
            sous_menu.setToolTip("Only useful when several readers run")
        groupe = QActionGroup(sous_menu)
        courant = model.duration_mode
        choix = [(mode, self.model.DURATION_MODE_LABELS[mode]) for mode in self.model.DURATION_MODES]
        for position, (mode, libelle) in enumerate(choix + [
                (f"reader:{r.name}", f"{r.name} only") for r in lecteurs]):
            if position == len(choix):
                sous_menu.addSeparator()
            action = sous_menu.addAction(libelle)
            action.setCheckable(True)
            action.setChecked(mode == courant)
            action.setActionGroup(groupe)
            action.triggered.connect(lambda _=False, m=mode: self.set_duration_mode(m))

    def set_duration_mode(self, mode: str) -> None:
        """Retenu dans les preferences, pour tous les runs ouverts."""
        preferences = (getattr(self, "preferences", None)
                       or getattr(self._run_host, "preferences", None))
        if preferences is not None:
            preferences.set_saved_value("duration_mode", mode)
        else:
            self.model.set_duration_mode(mode)
            self.profile_model.set_duration_mode(mode)

    def set_duration_column_visible(self, visible: bool) -> None:
        """Retenu dans les preferences, pour tous les runs ouverts."""
        preferences = (getattr(self, "preferences", None)
                       or getattr(self._run_host, "preferences", None))
        if preferences is not None:
            preferences.set_saved_value("show_duration", bool(visible))
        else:
            self.tree_columns.set_duration_visible(visible)
            self.profile_tree_columns.set_duration_visible(visible)

    def _config_retenue(self, workspace: str) -> str:
        """Chemin du fichier de configuration choisi pour ce workspace, ou "".

        Range par workspace : on passe d'un projet a l'autre, et le fichier
        retenu pour l'un ne veut rien dire pour l'autre.
        """
        if self.run_tabs:
            entry = self.run_tabs.entry_for(self)
            if entry is not None:
                retained = entry.configurations.get(str(Path(workspace).resolve()))
                if retained:
                    return retained
        table = self.settings.value(K_CONFIG, {}) or {}
        return str(table.get(workspace, "")) if isinstance(table, dict) else ""

    def _retenir_config(self, workspace: str, chemin: str) -> None:
        if self.run_tabs and self.run_tabs.entry_for(self) is not None:
            self.run_tabs.configuration_path(self, workspace, chemin)
            self.run_tabs.schedule_save()
            return
        table = dict(self.settings.value(K_CONFIG, {}) or {})
        if not isinstance(table, dict):
            table = {}
        config = Path(chemin)
        if not config.is_absolute():
            config = Path(workspace) / config
        try:
            # Relatif au workspace : le projet peut etre deplace ou clone sur
            # un autre PC sans que le choix memorise devienne caduc.
            retenu = str(config.resolve().relative_to(Path(workspace).resolve()))
        except ValueError:
            retenu = str(config.resolve())
        table[workspace] = retenu
        self.settings.setValue(K_CONFIG, table)

    def _run_configuration_path(self, path: str) -> str:
        if self.run_tabs and self.workspace is not None:
            return self.run_tabs.configuration_path(self, self.workspace.path, path)
        return path
        self.settings.sync()

    def _sync_run_configuration(self, path, *, allow_update=True, force=False, keep=False, local_edits=False):
        if self.run_tabs and self.workspace is not None:
            return self.run_tabs.configuration_sync(self, path, allow_update=allow_update,
                                                    force=force, keep=keep, local_edits=local_edits)
        from runner.domain.configuration_sync import SourceState
        return SourceState()

    def _remember_workspace(self, chemin: str) -> None:
        recents = [chemin] + [p for p in self.settings.value(K_RECENT, [], type=list)
                              if p != chemin]
        recents = recents[:8]
        self.settings.setValue(K_RECENT, recents)
        self.settings.setValue(K_LAST, chemin)

        self.workspace_combo.blockSignals(True)
        self.workspace_combo.clear()
        self.workspace_combo.addItems(recents)
        self.workspace_combo.setCurrentText(chemin)
        self.workspace_combo.blockSignals(False)

    # =====================================================================
    # Run
    # =====================================================================

    @Slot()
    def run_selected(self) -> None:
        if self.profile_tree_button.isChecked() and self._active_execution_profile is not None:
            keys = [key for key in self.profile_model.checked_nodeids() if self.profile_model.locations[key][1] == 0]
            total = self.profile_model.sequence_length * self.profile_model.repetitions
            if not keys:
                return
            if len(keys) == total:
                self._start_profile(self._active_execution_profile)
            else:
                self.profile_run_tree.run_checked(keys)
        elif not self.profile_tree_button.isChecked():
            self._start(self.model.checked_nodeids())

    def _clear_execution_profile(self) -> None:
        self._active_execution_profile = None
        self.run_name_button.setText(self._pending_run_name or "Run name (optional)")
        self.run_name_button.setEnabled(True)
        self.profile_chip.hide()
        self.run_button.setText("Run tests")
        self.run_button.setToolTip("Run the selected tests  (F5)")
        self.status_label.setText("Execution profile unloaded")
        self._set_profile_tree_visible(False)
        self._update_actions()

    def _edit_run_name(self) -> None:
        self.run_name_edit.setText(self._pending_run_name)
        self.run_name_stack.setCurrentWidget(self.run_name_edit)
        self.run_name_edit.setFocus()
        self.run_name_edit.selectAll()

    def _save_run_name(self) -> None:
        self._pending_run_name = self.run_name_edit.text().strip()
        self.run_name_button.setText(self._pending_run_name or "Run name (optional)")
        self.run_name_stack.setCurrentWidget(self.run_name_button)
        if self.run_tabs:
            self.run_tabs.refresh_labels()
            self.run_tabs.schedule_save()

    def _profile_configuration_path(self, profile: ExecutionProfile) -> str:
        """Use embedded YAML when present, otherwise the current Run Tests YAML."""
        if self.run_tabs or not profile.configuration_name and not profile.configuration_text:
            return self.workspace.config_path if self.workspace is not None else ""
        root = Path(QStandardPaths.writableLocation(
            QStandardPaths.AppDataLocation)) / "profile-configurations"
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{profile.profile_id}-{profile.configuration_name}"
        path.write_text(profile.configuration_text, encoding="utf-8")
        return str(path)

    def _start_profile(self, profile: ExecutionProfile, *, selection=None) -> None:
        if (self.workspace is None or self.service.busy
                or self.run_tabs and self.run_tabs.is_locked(self)):
            return
        if not self._workspace_ready():
            self.status_label.setText('Collect the selected workspace before running tests')
            return
        if not self.disabled_tests.check_launch(profile.sequence, strict=True):
            return
        missing = [nodeid for nodeid in profile.sequence
                   if nodeid not in getattr(self.model, "_by_nodeid", {})]
        if missing:
            self.campaign_sync.review(profile)
            return
        if not self.results.source.save():
            return
        python = self._require_interpreter()
        if not python:
            return
        try:
            config_path = self._profile_configuration_path(profile)
        except OSError as exc:
            ErrorDialog.show_error(
                self, "Could not prepare the profile configuration",
                "The embedded YAML file could not be written.", str(exc))
            return
        self._running_execution_profile = profile
        readers = self._readers_to_run()
        self._run_id = history.nouvel_identifiant()
        self._build_number = self.history.next_build_number()
        self.results.set_log_build(self._build_number)
        request = RunRequest(
            workspace=self.workspace.path,
            interpreter=python,
            nodeids=tuple(profile.sequence),
            readers=readers,
            config_path=config_path,
            sequential=self.workspace.reader_mode == MODE_SEQUENTIEL,
            run_id=self._run_id,
            junit_dir=str(self.history.racine),
            build_number=self._build_number,
            collection_errors=deepcopy(self._collection_errors),
        )
        if self.run_tabs:
            self.run_tabs.submit(self, request, self.workspace.env, profile, selection=selection)
        else:
            self.profile_run_tree.selection = selection
            try:
                self.service.start_profile(
                    request, self.workspace.env, profile.sequence,
                    repetitions=profile.execution.repetitions,
                    rerun_failures=profile.execution.rerun_failures,
                    stop_after_failure=profile.execution.stop_after_failure,
                    step_overrides=effective_step_overrides(profile))
            except (OSError, UnicodeError, ProfileValidationError) as exc:
                ErrorDialog.show_error(self, "Could not prepare profile parameters", str(exc))

    @Slot()
    def rerun_failed(self) -> None:
        if self.profile_tree_button.isChecked():
            keys = self.profile_run_tree.failed_keys()
            if keys:
                self.profile_run_tree.launch(keys)
            else:
                self.status_label.setText('No failed test to re-run')
            return
        echecs = self.model.failed_nodeids(include_not_run=True)
        if not echecs:
            self.status_label.setText("No failed test to re-run")
            return
        self._start(echecs)

    def _start(self, nodeids: list, *, preserve_results: bool = False) -> None:
        if (self.workspace is None or not nodeids or self.service.busy
                or self.run_tabs and self.run_tabs.is_locked(self)):
            return
        if not self._workspace_ready():
            self.status_label.setText('Collect the selected workspace before running tests')
            return
        nodeids = self.disabled_tests.check_launch(nodeids)
        if not nodeids:
            return

        # Une correction encore dans le tampon de l'editeur ferait relancer la
        # version d'avant, et chercher pourquoi elle n'a rien change.
        if not self.results.source.save():
            ErrorDialog.show_error(
                self, "Could not save the source",
                "The file you edited could not be written, so the run would "
                "use the previous version.",
                str(self.results.source.path() or ""))
            return

        python = self._require_interpreter()
        if not python:
            return

        self._running_execution_profile = None
        lecteurs = self._readers_to_run()
        self._run_id = history.nouvel_identifiant()
        self._build_number = self.history.next_build_number()
        self.results.set_log_build(self._build_number)
        requete = RunRequest(
            workspace=self.workspace.path,
            interpreter=python,
            nodeids=tuple(nodeids),
            readers=lecteurs,
            config_path=self.workspace.config_path,
            sequential=self.workspace.reader_mode == MODE_SEQUENTIEL,
            run_id=self._run_id,
            junit_dir=str(self.history.racine),
            build_number=self._build_number,
            collection_errors=deepcopy(self._collection_errors),
        )
        # Bind the context-menu intent to this request, including queued runs.
        self._preserve_results_run_id = requete.run_id if preserve_results else ""
        if self.run_tabs:
            self.run_tabs.submit(self, requete, self.workspace.env)
        else:
            self.service.start(requete, self.workspace.env)


    def _readers_to_run(self) -> tuple:
        """Les lecteurs coches, dans l'ordre des colonnes.

        Leur `index` est conserve tel quel : c'est lui qui range un resultat
        dans la bonne colonne et la bonne console. Renumeroter les lecteurs
        restants ferait atterrir les verdicts du deuxieme dans la colonne du
        premier des qu'on en decoche un.
        """
        declares = self.workspace.readers if self.workspace else ()
        if len(declares) <= 1:
            return declares
        retenus = set(self.readers_bar.selected_indexes())
        return tuple(l for l in declares if l.index in retenus)

    @Slot()
    def stop_run(self) -> None:
        """Arrete ce qui tourne -- un run normal, ou une serie de stress-test.

        Un seul bouton pour les deux : avant, arreter un stress-test passait
        par le bouton d'un bandeau a part, qu'il fallait d'abord retrouver.
        """
        if self.service.busy:
            self.service.cancel()
            self.status_label.setText("Stopping…")
            self._update_actions()
        elif self._stress_worker is not None:
            self._arreter_stress()
            self.status_label.setText("Stopping…")

    def _toggle_run_pause(self):
        if self.service.pause_state == 'running':
            self.service.request_pause()
        else:
            self.service.resume()

    # Tous les libelles que prend la place de lancement, Run comme Pause.
    LAUNCH_LABELS = ("Run tests", "Run profile", "Add to queue", "Queued",
                     "Pause", "Cancel pause", "Resume")

    def _equalize_launch_buttons(self) -> None:
        """Run et Pause occupent la meme place : meme largeur, quel que soit le texte.

        Pause remplace Run pendant un run. A 85 px contre 122, Stop et Re-run
        glissaient vers la gauche au lancement, puis revenaient avec
        « Cancel pause » : toute la rangee bougeait sous la souris.
        """
        buttons = (self.run_button, self.pause_button)
        if getattr(self, "_launch_sync", None) is None:
            # La taille de texte des preferences et le changement de style de
            # Pause (« Resume » en vert) changent la police APRES ce calcul :
            # mesurer une fois ne suffisait pas, le gras plus large de la
            # police reelle redonnait au bouton une largeur a lui.
            self._launch_sync = _LaunchButtonsSync(self)
            for button in buttons:
                button.installEventFilter(self._launch_sync)
        # La police reelle de chaque bouton, apres feuille de style et preferences.
        widest = max(button.fontMetrics().horizontalAdvance(label)
                     for button in buttons for label in self.LAUNCH_LABELS)
        width = widest + 64
        # Contenu centre, l'icone glissait a chaque libelle (Pause, Cancel
        # pause, Resume) : il part d'une marge fixe, qui centre le plus long.
        inset = max(t.SPACE_2, (width - widest - self.run_button.iconSize().width() - 6) // 2)
        style = f"QPushButton {{ text-align: left; padding-left: {inset}px; }}"
        self._launch_sync.busy = True
        try:
            for button in buttons:
                if button.minimumWidth() != width:
                    button.setMinimumWidth(width)
                button.setMaximumWidth(16777215)
                if button.styleSheet() != style:
                    button.setStyleSheet(style)
        finally:
            self._launch_sync.busy = False

    def _style_pause_button(self):
        state = self.service.pause_state
        self.pause_button.setObjectName('Run' if state == 'paused' else 'Pause')
        self.pause_button.style().unpolish(self.pause_button)
        self.pause_button.style().polish(self.pause_button)
        self.pause_button.setIcon(icons.icon('mdi.play' if state == 'paused' else
                                            'mdi.undo-variant' if state == 'pending' else 'mdi.pause',
                                            t.ON_RUN if state == 'paused' else t.status_color(Status.SKIPPED)))

    def _on_pause_changed(self, state):
        self.pause_button.setText('Resume' if state == 'paused' else
                                  'Cancel pause' if state == 'pending' else 'Pause')
        self._style_pause_button()
        self.pause_button.setToolTip('Continue with the next test in this run.' if state == 'paused' else
                                    'Cancel the pause request and keep running.' if state == 'pending' else
                                    'Pause after the current test finishes; its setup, execution and teardown complete normally.')
        if not self.service.busy or self.service._stopping:
            return
        if state == 'paused':
            if hasattr(self, '_flush_live_output'):
                self._flush_live_output()
                self.model.clear_running_tests()
            self._set_status_live(f'Paused · {len(self._archive_run_nodeids)} tests')
            self.live_dot.pause()
            self._elapsed.stop()
        elif state == 'pending':
            self._set_status_live('Pause requested — waiting for the current test to finish')
        else:
            self._set_status_live(f'Running {len(self._archive_run_nodeids)} tests…')
            self._elapsed.start()

    def _set_status_live(self, texte: str) -> None:
        """Style "en cours" du label de statut : couleur pleine et gras au
        lieu du gris attenue du repos.

        Le meme traitement sert un run normal ET une serie de stress-test --
        un seul endroit a regarder, plutot qu'un widget dedie a part qui
        finit par se cacher dans un coin qu'on ne regarde plus.
        """
        couleur = t.status_color(Status.RUNNING)
        # Nom d'objet + regle globale (`QLabel#StatusLive` dans theme.py),
        # jamais `setStyleSheet()` directement sur ce label : loge dans le
        # badge `live_chip`, lui-meme dans la barre de statut de la fenetre,
        # une feuille posee ici faisait dessiner a Qt un contour fantome
        # autour de la ligne qui le contient. `unpolish`/`polish` est
        # necessaire ici (et pas ailleurs dans ce fichier) parce que ce
        # label existant change de nom d'objet en cours de vie -- les autres
        # ne font que naitre avec le bon nom.
        self.status_label.setObjectName("StatusLive")
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        self.status_label.setText(texte)
        self.live_dot.set_color(couleur)
        self.live_dot.start()
        # Match the flat status bar used by the application's clean UI.
        self.live_chip.setStyleSheet("")

    def _set_status_idle(self, texte: str) -> None:
        self.status_label.setObjectName("Muted")
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        self.status_label.setText(texte)
        self.live_dot.stop()
        self.live_chip.setStyleSheet("")

    @Slot(object)
    def _on_run_started(self, request: RunRequest) -> None:
        self._main_run_total = request.total_tests
        self._run_collection_errors = deepcopy(getattr(request, 'collection_errors', {}))
        self._refresh_collection_warning()
        preserve_results = (getattr(self, '_preserve_results_run_id', '') == request.run_id
                            and bool(request.run_id))
        self._preserve_results_run_id = ''
        from runner.domain.history_profile import capture_profile
        self._archive_replay_profile = capture_profile(
            request, self._running_execution_profile,
            getattr(self, "_pending_run_name", ""))
        self._archive_run_nodeids = tuple(request.nodeids)
        self._profile_selection_timer.stop()
        self._profile_console_timer.stop()
        self._profile_pending_console.clear()
        self._profile_batch_output.clear()
        profile = self._running_execution_profile
        selection = self.profile_run_tree.selection if profile is not None else None
        display_profile = selection.profile if selection is not None else profile
        from runner.ui.campaign_archive import begin as begin_campaign_archive
        begin_campaign_archive(self, display_profile, selection)
        preserve_profile = selection is not None and getattr(self, '_displayed_profile', None) == display_profile
        preserve_results = preserve_results or preserve_profile
        if not preserve_profile:
            self._profile_selected_key = None
            self._profile_reports = {}
            self._profile_live_details.clear()
        self.profile_run_tree.begin_run(preserve_profile)
        from runner.domain.profile_logs import ProfileLogIndex
        previous_logs = self._profile_logs if preserve_profile else None
        self._profile_logs = None
        self._archive_log_root = None
        if self.workspace is not None:
            log_root = self.workspace.log_root
            if request.config_path:
                log_root = Workspace.load(request.workspace, request.config_path).log_root
            self._archive_log_root = log_root
            if profile is not None:
                self._profile_logs = ProfileLogIndex(log_root, request.build_number)
                if previous_logs is not None:
                    self._profile_logs.paths.update(previous_logs.paths)
        self._profile_count_statuses = {} if profile is not None else None
        self._profile_verdict_counts = Counter()
        self._profile_execution_total = request.total_tests
        self.tree_view_switch.setVisible(profile is not None)
        if profile is not None:
            self._displayed_profile = display_profile
            self.profile_model.configuration_base = getattr(self.workspace, 'settings', {})
            if not preserve_profile:
                self.profile_model.prepare(display_profile, request.readers)
            else:
                self.profile_model.set_readers(request.readers)
            self._size_reader_columns(self.profile_tree, self.profile_model)
            if not preserve_profile:
                self.profile_tree.expandToDepth(1)
            self._set_profile_tree_visible(True)
            if not preserve_profile:
                first = self.profile_model.index_for_nodeid(self.profile_model.key(0))
                self.profile_tree.setCurrentIndex(first)
            else:
                self._refresh_profile_selection()
        else:
            self._displayed_profile = None
            self._set_profile_tree_visible(False)
        self._profile_detail_by_reader = {}
        self.profile_progress_label.hide()
        self.view_failures_button.hide()
        self.view_differences_button.hide()
        self._profile_progress_done = 0 if self._running_execution_profile else None
        if hasattr(self, 'tree_results'):
            self.tree_results.start_run(request, preserve_results=preserve_results)
        else:
            self.model.clear_statuses()
        self.model.clear_stress_annotation()
        self._stress_counts = None
        self._stress_previous_counts = None
        self.stress_progress.hide()
        self.run_header.set_repeat_context(False)
        self.results.begin_run(preserve_results=preserve_results,
                               nodeids=tuple(self.model._by_nodeid))
        self.results.select_run_readers(request.readers)
        if profile is not None:
            self.profile_results.select_run_readers(request.readers)
        if hasattr(self, 'tree_results') and not self.profile_tree_button.isChecked():
            self._select_test(self.tree.currentIndex())

        self.progress.setVisible(True)
        self.progress.setRange(0, max(1, request.total_tests))
        # Les statuts viennent d'etre effaces : le decompte de l'arbre est a
        # zero, et les pastilles s'y alignent comme partout ailleurs.
        self._rafraichir_compteurs()

        # Un filtre pose sur le run precedent masquerait les resultats du
        # nouveau au fur et a mesure qu'ils arrivent.
        self._clear_status_filter()

        self.remaining_pill.set_value(request.total_tests)
        self.remaining_pill.setVisible(True)

        self._seconds = 0
        self.elapsed_label.setText(format_duration(0, precision=0))
        self._elapsed.start()
        self._set_status_live(f"Running {len(request.nodeids)} tests…")
        self._update_actions()

    @Slot(object)
    def _on_outcome(self, outcome) -> None:
        connu = self.model.apply_outcome(outcome.nodeid, outcome.status,
                                         outcome.reader_index)
        if not connu:
            # Collecte non reproductible : le test a tourne sous un identifiant
            # que l'arbre ne connait pas. Le signaler vaut mieux que le perdre.
            self.status_label.setText(f"Unexpected test id: {outcome.nodeid}")

        self._refresh_live_counts()
        self.results.update_statuses(outcome.nodeid,
                                     self.model.display_statuses_for_nodeid(outcome.nodeid),
                                     reader_index=outcome.reader_index)
        if hasattr(self, 'tree_results') and outcome.nodeid == self.results._nodeid:
            self.tree_results.show_origin([outcome.nodeid])

    def _refresh_live_counts(self) -> None:
        now = time.monotonic()
        if now - getattr(self, '_last_live_refresh', 0.0) < 0.05:
            # Keep the final update of a burst, even if no more results arrive.
            if not self._profile_counts_timer.isActive():
                self._profile_counts_timer.start()
            return
        self._last_live_refresh = now
        self._rafraichir_compteurs()

    def _rafraichir_compteurs(self) -> None:
        """Aligne les pastilles et l'avancement sur l'etat reel de l'arbre.

        Elles s'incrementaient d'un a chaque signal recu, ce qui suppose que
        pytest rapporte chaque test une fois et une seule. Il en rapporte deux
        pour un test rejoue, ou pour une erreur de setup suivie d'un verdict :
        le total affiche depassait alors le nombre de tests, et rien ne le
        remettait d'aplomb avant le run suivant.
        """
        rendus = self._run_status_counts()
        for statut, pastille in self.pills.items():
            pastille.set_value(rendus.get(statut, 0))
        self.compass_ring.set_counts(rendus)
        self._refresh_execution_progress()

        if self._stress_previous_counts is not None:
            return

        faits = self._completed_executions()
        if getattr(self, '_profile_count_statuses', None) is not None:
            self.progress.setMaximum(max(1, self._profile_execution_total))
            if hasattr(self.compass_ring, 'set_remaining'):
                self.compass_ring.set_remaining(self._profile_execution_total - faits - self._run_status_counts().get(Status.NOT_RUN, 0))
        self.progress.setValue(faits)
        # Pas de `max(0, ...)` ici : la pastille borne deja, et c'est chez elle
        # que la regle a sa place -- « je n'affiche pas un reste negatif » est
        # son invariant, pas celui de la fenetre.
        self.remaining_pill.set_value(self.progress.maximum() - faits - self._run_status_counts().get(Status.NOT_RUN, 0))

    def _refresh_execution_progress(self) -> None:
        """One writer for Results: completed executions / expected executions."""
        total = self._main_run_total
        if getattr(self, '_profile_count_statuses', None) is not None:
            total = self._profile_execution_total
        if total > 0:
            done = min(total, max(0, self._completed_executions()))
            self.compass_pct.setText(f'{done} / {total}')
            self.compass_pct.setToolTip(
                f'{done} of {total} expected test/reader executions completed')
        else:
            self.compass_pct.setText('—')
            self.compass_pct.setToolTip('No run yet')

    @Slot(int, int)
    def _on_progress(self, faits: int, total: int) -> None:
        if self._running_execution_profile is not None:
            self._profile_progress_done = faits
            self.progress.setMaximum(max(1, self._profile_execution_total
                                         if getattr(self, '_profile_count_statuses', None) is not None else total))
        # Les nombres viennent de l'arbre, pas du compte de signaux porte par
        # le service : c'est la meme raison que pour les pastilles.
        self._refresh_live_counts()

    def _show_profile_detail(self, reader_index: int, detail: str) -> None:
        if reader_index == -1:
            self._profile_detail_by_reader = {}
        if reader_index >= 0:
            self._profile_detail_by_reader.pop(-1, None)
        self._profile_detail_by_reader[reader_index] = detail
        text = "\n".join((f"Reader {i + 1}: " if i >= 0 and len(self._profile_detail_by_reader) > 1 else "") + d
                         for i, d in sorted(self._profile_detail_by_reader.items()))
        # Keep the current reader visible; all readers remain in the tooltip.
        prefix = f"Reader {reader_index + 1}: " if len(self._profile_detail_by_reader) > 1 else ""
        self.profile_progress_label.setText(prefix + detail)
        self.profile_progress_label.setToolTip(text)
        self.profile_progress_label.show()

    def _view_run_failures(self) -> None:
        """Chaque clic va a l'echec suivant, et reboucle apres le dernier."""
        self._goto_next(lambda model, ligne: any(
            s.is_bad for s in ligne.statuses.values()))

    def _view_run_differences(self) -> None:
        """Chaque clic va au test suivant ou les lecteurs divergent."""
        self._goto_next(lambda model, ligne: model.is_divergent(ligne))

    def _goto_next(self, retenu) -> None:
        profil = self.left_stack.currentWidget() is self.profile_tree
        arbres = [(self.profile_tree, self.profile_model, True),
                  (self.tree, self.model, False)]
        if not profil:
            arbres.reverse()
        for vue, modele, est_profil in arbres:
            cible = self._suivant(vue, modele, retenu)
            if cible is None:
                continue
            if est_profil != profil:
                self._set_profile_tree_visible(est_profil)
            vue.setCurrentIndex(cible)
            vue.scrollTo(cible)
            onglets = self.profile_results.tabs if est_profil else self.results.tabs
            onglets.setCurrentIndex(ONGLET_DETAIL)
            return

    @staticmethod
    def _suivant(vue, modele, retenu):
        """Index du prochain test retenu apres la ligne courante de `vue`."""
        feuilles = modele.ordered_leaves()
        rang = {id(f): i for i, f in enumerate(feuilles)}

        def cachee(ligne):
            index = modele.createIndex(ligne.row, 0, ligne)
            while index.isValid():
                if vue.isRowHidden(index.row(), index.parent()):
                    return True
                index = index.parent()
            return False

        candidats = [f for f in feuilles if retenu(modele, f)]
        visibles = [f for f in candidats if not cachee(f)]
        candidats = visibles or candidats
        if not candidats:
            return None
        courant = vue.currentIndex().siblingAtColumn(0)
        depart = -1
        if courant.isValid():
            ligne = courant.internalPointer()
            if id(ligne) in rang:
                depart = rang[id(ligne)]
            else:
                # Un dossier : on part de son premier test, inclus.
                premiere = next(iter(ligne.leaves()), None)
                if premiere is not None and id(premiere) in rang:
                    depart = rang[id(premiere)] - 1
        suivant = next((f for f in candidats if rang[id(f)] > depart), candidats[0])
        return modele.createIndex(suivant.row, 0, suivant)

    def _show_failure_actions(self, reports) -> None:
        self.profile_model.finish()
        self.profile_tree.viewport().update()
        if self._profile_selected_key:
            self._profile_selection_timer.start()
        self._rafraichir_compteurs()
        self.view_failures_button.setVisible(any(r.failed for r in reports))
        self.view_differences_button.setVisible(self._has_differences())
        self.profile_progress_label.hide()

    def _has_differences(self) -> bool:
        """Dans l'arbre affiche : l'autre peut garder les verdicts d'un ancien run."""
        profil = self.left_stack.currentWidget() is self.profile_tree
        modele = self.profile_model if profil else self.model
        return any(modele.is_divergent(f) for f in modele.ordered_leaves())

    def _completed_executions(self) -> int:
        if self._stress_previous_counts is not None:
            return self._stress_previous_completed
        if getattr(self, '_profile_count_statuses', None) is not None:
            return sum(n for s, n in self._profile_verdict_counts.items() if s.is_executed)
        if self._stress_counts is not None:
            return sum(self._stress_counts.values())
        value = getattr(self, "_profile_progress_done", None)
        return sum(n for s, n in self._run_status_counts().items() if s.is_executed) if value is None else value

    def _run_status_counts(self) -> dict:
        """Shared snapshot for the result counters and completion notification."""
        if self._stress_previous_counts is not None:
            return dict(self._stress_previous_counts)
        if getattr(self, '_profile_count_statuses', None) is not None:
            return dict(self._profile_verdict_counts)
        if self._stress_counts is not None:
            return dict(self._stress_counts)
        if getattr(self, '_cleared_run_counts', None) is not None:
            return dict(self._cleared_run_counts)
        return self.model.status_counts()

    @Slot(list)
    def _on_run_finished(self, rapports: list) -> None:
        self._show_failure_actions(rapports)
        self._elapsed.stop()
        self.progress.setVisible(False)

        self.remaining_pill.setVisible(False)
        self._archiver(rapports)

        annule = any(r.cancelled for r in rapports)
        global_errors = [
            f"{r.reader.name or 'Test interpreter'}\n{issue}"
            for r in rapports if not r.cancelled for issue in r.issues
        ]
        comptes = {}
        for rapport in rapports:
            for statut, nombre in rapport.counts.items():
                comptes[statut] = comptes.get(statut, 0) + nombre
        echecs = failure_summary(comptes)
        if annule:
            resume = "Run stopped"
        elif global_errors:
            resume = "Execution completed with errors"
        elif echecs:
            resume = echecs
        else:
            resume = "All tests passed"
        from runner.domain.collection_state import summary as collection_summary
        collection = collection_summary(self._run_collection_errors)
        if collection:
            resume = ('Executed tests passed' if resume == 'All tests passed' else resume)
            resume += ' · Collection incomplete · ' + collection
        from runner.ui.campaign_archive import result as campaign_result
        from runner.domain.campaign_coverage import summary as coverage_summary
        incomplete = coverage_summary([campaign_result(self, r.reader.index) for r in rapports])
        if incomplete:
            resume = ('Executed tests passed · ' if resume == 'All tests passed' else resume + ' · ') + incomplete
        self._set_status_idle(f"{resume} · {format_duration(self._seconds, precision=0)}")
        # La duree est deja dans le resume : la laisser aussi a cote
        # l'afficherait deux fois.
        self.elapsed_label.clear()
        self.results.refresh_logs()
        self._update_actions()
        if not annule:
            self._notifier_fin_de_run(resume)
        if global_errors:
            ErrorDialog.show_diagnostics(
                self, "Execution error", "\n\n".join(dict.fromkeys(global_errors)),
                self.results.show_output)

    def _notifier_fin_de_run(self, resume: str) -> None:
        """Notification systeme : le run a souvent fini pendant qu'on faisait
        autre chose, et rien d'autre ne le signale une fois la fenetre hors
        de vue.

        Les quatre compteurs sont TOUJOURS les quatre, meme a zero : contrairement
        aux pastilles de la barre d'etat, une notification qui disparait ne se
        relit pas -- mieux vaut le zero explicite qu'un compte qu'on devine absent.
        """
        preferences = getattr(self, "preferences", None) or getattr(self._run_host, "preferences", None)
        if preferences is not None and not preferences.values["notify_end"]:
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        rendus = self._run_status_counts()
        if getattr(self, '_profile_count_statuses', None) is not None:
            # Aggregate reports keep only the final retry verdict; the visible
            # counters include every attempt, so do not reuse their success title.
            resume = 'Profile run finished'
        detail = (
            f"{rendus.get(Status.PASSED, 0)} passed · "
            f"{rendus.get(Status.FAILED, 0)} failed · "
            f"{rendus.get(Status.SKIPPED, 0)} skipped · "
            f"{rendus.get(Status.ERROR, 0)} error · "
            f"{rendus.get(Status.NOT_RUN, 0)} not run"
        )
        icone = (QSystemTrayIcon.Critical
                if rendus.get(Status.FAILED, 0) or rendus.get(Status.ERROR, 0)
                else QSystemTrayIcon.Information)
        self._tray.showMessage(resume, detail, icone)

    def _archiver(self, rapports: list) -> None:
        """Depose un run par lecteur dans l'historique.

        Un lecteur, une entree : chacun a ses compteurs, sa sortie et son
        verdict. Un total agrege masquerait lequel a echoue, ce qui est
        justement la question quand on teste la meme suite sur deux lecteurs.

        Un run ANNULE n'est pas archive : ses compteurs sont ceux de ce qui a
        eu le temps de passer, et compares aux runs entiers ils feraient
        passer des tests jamais joues pour des tests instables.
        """
        if self._run_id is None or self.workspace is None:
            return

        from runner.ui.report_capture import capture_report
        profile = self._running_execution_profile
        joues = (
            list(profile.sequence) * profile.execution.repetitions
            if profile is not None else list(getattr(self, "_archive_run_nodeids", self.model.nodeids())))
        for rapport in rapports:
            if rapport.cancelled and not getattr(self, '_archive_campaign', None):
                continue
            analysis = capture_report(self, rapport)
            entree = history.RunEntry(
                id=self._run_id,
                timestamp=time.time(),
                workspace=self.workspace.path,
                build_number=self._build_number,
                log_root=str(getattr(self, "_archive_log_root", None) or self.workspace.log_root),
                reader=rapport.reader.name,
                duration=rapport.duration,
                exit_code=rapport.exit_code,
                counts={s.name: n for s, n in rapport.counts.items()},
                nodeids=tuple(joues),
                test_statuses={nodeid: self.model.statuses_for_nodeid(nodeid).get(rapport.reader.index, Status.PENDING).name for nodeid in joues},
                failed_nodeids=tuple(
                    self.model.failed_nodeids_for(rapport.reader.index)),
                junit_path=rapport.junit_path,
                run_kind="profile" if profile is not None else "classic",
                profile_name=profile.name if profile is not None else "",
                replay_profile=getattr(self, "_archive_replay_profile", None),
                campaign_coverage=analysis['coverage'],
                collection_errors=deepcopy(self._run_collection_errors),
                analysis_data=analysis,
            )
            output = (rapport.output if profile is None
                      or profile.reports.save_complete_logs else "")
            self.history.add(entree, output)
        self._run_id = None
        self._build_number = None
        self._running_execution_profile = None

    def _tick(self) -> None:
        self._seconds += 1
        self.elapsed_label.setText(f"{format_duration(self._seconds, precision=0)}")

    # =====================================================================
    # Interactions de l'arbre
    # =====================================================================

    @Slot(QModelIndex)
    def _on_tree_clicked(self, index: QModelIndex) -> None:
        self._select_test(index)

    @Slot(QModelIndex, QModelIndex)
    def _on_tree_current(self, index: QModelIndex, _precedent: QModelIndex) -> None:
        self._select_test(index)

    def _select_test(self, index: QModelIndex) -> None:
        """Montre la fiche de ce qui est pointe : un test, ou un regroupement.

        Un regroupement ne restait auparavant lie a rien : la fiche gardait le
        test precedent a l'ecran, et l'on croyait lire le dossier qu'on venait
        de cliquer.
        """
        if not index.isValid():
            return
        premiere = index.siblingAtColumn(0)
        nodeid = self.model.data(premiere, NODEID_ROLE)
        if nodeid:
            self.results.show_test(
                nodeid, self.model.display_statuses_for_nodeid(nodeid),
                self.workspace.path if self.workspace else "",
                self._markers_by_nodeid.get(nodeid, ()),
                self._recent_runs_for(nodeid), self.history.last_seen(nodeid))
            if hasattr(self, 'disabled_tests'):
                self.disabled_tests.show_details(nodeid)
            if hasattr(self, 'tree_results'):
                self.tree_results.show_origin([nodeid])
            return

        noeud = self.model.data(premiere, NODE_ROLE)
        if noeud is not None and noeud.collection_error:
            chemin, nom = self._situer(premiere)
            segments = [noeud.name]
            parent = premiere.parent()
            while parent.isValid():
                segments.insert(0, self.model.data(parent, NODE_ROLE).name)
                parent = parent.parent()
            source = (source_path(self.workspace.path, "/".join(segments))
                      if self.workspace else None)
            self.results.show_collection_error(chemin, nom, noeud.collection_error, source)
            if hasattr(self, 'tree_results'):
                self.tree_results.show_origin([])
            return

        compteurs, echecs = self.model.subtree_summary(premiere)
        chemin, nom = self._situer(premiere)
        source, saut = self._source_du_groupe(premiere)
        nodeids = self.model.leaf_nodeids_under(premiere)
        self.results.show_group(chemin, nom, self.model.readers,
                                compteurs, echecs, source, saut, nodeids)
        if hasattr(self, 'tree_results'):
            self.tree_results.show_origin(nodeids)
        if hasattr(self, 'disabled_tests'):
            self.disabled_tests.show_details(self.model.activation_target(premiere))

    def _recent_runs_for(self, nodeid: str) -> dict[int, list[Status]]:
        """Mini-tendance de ce test, par lecteur -- absente des lecteurs qui
        n'ont encore aucun run enregistre pour lui."""
        lecteurs = self.model.readers or (Reader("", 0),)
        resultat = {}
        for lecteur in lecteurs:
            runs = self.history.recent_statuses(nodeid, lecteur.name)
            if runs:
                resultat[lecteur.index] = runs
        return resultat

    def _source_du_groupe(self, index: QModelIndex) -> tuple:
        """Fichier a montrer pour ce regroupement, et ou s'y placer.

        Un dossier n'a pas de source. Un module en a une, et on l'ouvre en
        haut. Un noeud de fonction -- un test parametre, qui porte ses cas en
        enfants -- ouvre le fichier ET saute a sa definition : c'est ce qu'on
        attend en cliquant sur un nom de test, parametre ou non.

        Le nodeid manque a un regroupement, mais celui de n'importe laquelle
        de ses feuilles porte le meme fichier avant son premier `::`.
        """
        noeud = self.model.data(index, NODE_ROLE)
        if noeud is None or noeud.kind is Kind.FOLDER or self.workspace is None:
            return None, ""

        temoin = self.model.first_leaf_nodeid(index)
        chemin = source_path(self.workspace.path, temoin)
        if chemin is None:
            return None, ""
        # Le saut se deduit du nodeid : `function_line` y lit le dernier
        # segment. Sur un module on n'en veut pas -- s'ouvrir sur le premier
        # test venu ferait manquer tout ce qui le precede.
        return chemin, (temoin if noeud.kind is Kind.TEST else "")

    def _situer(self, index: QModelIndex) -> tuple[str, str]:
        """Chemin des ancetres, et nom du noeud lui-meme."""
        nom = self.model.data(index) or ""
        ancetres = []
        parent = index.parent()
        while parent.isValid():
            ancetres.append(self.model.data(parent) or "")
            parent = parent.parent()
        return " / ".join(reversed(ancetres)), nom

    @Slot(str)
    def _goto_test(self, nodeid: str) -> None:
        """Un echec clique dans la fiche de groupe : l'arbre y va."""
        index = self.model.index_for_nodeid(nodeid)
        if not index.isValid():
            return
        self.tree.setCurrentIndex(index)
        self.tree.scrollTo(index)

    # =====================================================================
    # Menu contextuel de l'arbre
    # =====================================================================

    # Filet de securite de "Run until it fails" : sans lui, un test qui ne
    # casse jamais tournerait indefiniment, sans que rien ne le dise.
    STRESS_CAP_UNTIL_FAIL = 50

    def _menu_contextuel_arbre(self, point) -> None:
        index = self.tree.indexAt(point)
        # Meme geste qu'un clic : la fiche affichee suit le noeud sur lequel
        # on vient de faire un clic droit, pas celui d'avant.
        if index.isValid():
            self.tree.setCurrentIndex(index)
        menu = self._tree_context_menu(index)
        if menu.actions():
            menu.exec_(self.tree.viewport().mapToGlobal(point))

    def _tree_context_menu(self, index) -> QMenu:
        premiere = index.siblingAtColumn(0)
        nodeid = self.model.data(premiere, NODEID_ROLE)

        menu = QMenu(self)
        if nodeid:
            self._construire_menu_test(menu, nodeid)
        elif index.isValid():
            self._construire_menu_groupe(menu, premiere)
        if hasattr(self, 'tree_results'):
            if menu.actions():
                menu.addSeparator()
            self.tree_results.refresh()
            menu.addAction(self.tree_results.export_action)
            menu.addAction(self.tree_results.qualification_action)
            menu.addAction(self.tree_results.update_qualification_action)
            menu.addAction(self.tree_results.action)
        return menu

    def _construire_menu_test(self, menu: QMenu, nodeid: str) -> None:
        entry = self.run_tabs.entry_for(self) if self.run_tabs else None
        occupe = (self.service.busy or self._stress_worker is not None
                  or entry is not None and entry.state == "running")
        action_run = menu.addAction(
            icons.icon("mdi.play"), "Run only this test",
            lambda: self._start([nodeid], preserve_results=True))
        action_run.setEnabled(not occupe)

        action_until = menu.addAction(
            icons.icon("mdi.repeat"), "Run until it fails…",
            lambda: self._lancer_stress(nodeid, MODE_UNTIL_FAIL,
                                        self.STRESS_CAP_UNTIL_FAIL))
        action_until.setEnabled(not occupe)

        action_n_fois = menu.addAction(
            icons.icon("mdi.layers-triple-outline"), "Run N times…",
            lambda: self._demander_run_n_fois(nodeid))
        action_n_fois.setEnabled(not occupe)

        menu.addSeparator()
        menu.addAction(icons.icon("mdi.content-copy"), "Copy nodeid",
                       lambda: QApplication.clipboard().setText(nodeid))

        echec = self._echec_connu_pour(nodeid)
        action_trace = menu.addAction(
            icons.icon("mdi.content-copy"), "Copy failure trace",
            lambda: QApplication.clipboard().setText(f"{echec.title}\n\n{echec.body}"))
        action_trace.setEnabled(echec is not None)

        menu.addSeparator()
        menu.addAction(icons.icon("mdi.file-outline"), "Open file",
                       lambda: self.results.show_tab(ONGLET_SOURCE))
        self.disabled_tests.add_menu_action(menu, nodeid)
        if self.model._by_nodeid.get(nodeid) in self.model._blocked_rows:
            for action in (action_run, action_until, action_n_fois):
                action.setEnabled(False)

    def _construire_menu_groupe(self, menu: QMenu, index: QModelIndex) -> None:
        occupe = self.service.busy or self._stress_worker is not None
        nodeids = self.model.leaf_nodeids_under(index)
        action_run = menu.addAction(
            icons.icon("mdi.play"), "Run only this",
            lambda: self._start(nodeids, preserve_results=True))
        action_run.setEnabled(not occupe and bool(nodeids))
        target = self.model.activation_target(index)
        if target:
            self.disabled_tests.add_menu_action(menu, target, group=True)
        if index.internalPointer() in self.model._blocked_rows:
            action_run.setEnabled(False)

        noeud = self.model.data(index, NODE_ROLE)
        if noeud is not None and noeud.kind is not Kind.FOLDER:
            menu.addSeparator()
            menu.addAction(icons.icon("mdi.file-outline"), "Open file",
                           lambda: self.results.show_tab(ONGLET_SOURCE))

    def _echec_connu_pour(self, nodeid: str):
        """Le dernier echec connu de ce test, tous lecteurs confondus.

        Assez pour activer "Copy failure trace" : le menu ne pretend pas
        choisir LE bon lecteur quand plusieurs ont echoue differemment, il
        prend juste le premier qui a quelque chose a montrer.
        """
        for lecteur in (self.model.readers or (Reader("", 0),)):
            echec = self.results.failure_for(nodeid, lecteur.index)
            if echec is not None and echec.kind != "skip":
                return echec
        return None

    # =====================================================================
    # "Run until it fails" / "Run N times"
    # =====================================================================

    def _demander_run_n_fois(self, nodeid: str) -> None:
        dialogue = RunNTimesDialog(20, self)
        if dialogue.exec() == QDialog.Accepted:
            self._lancer_stress(nodeid, MODE_N_TIMES, dialogue.count())

    def _lancer_stress(self, nodeid: str, mode: str, cap: int) -> None:
        if (self.workspace is None or self.service.busy
                or self._stress_worker is not None
                or self.run_tabs and (self.run_tabs.busy or self.run_tabs.is_locked(self))):
            return
        if not self._workspace_ready():
            self.status_label.setText('Collect the selected workspace before running tests')
            return
        if not self.disabled_tests.check_launch([nodeid], strict=True):
            return

        # Meme garde qu'un run normal : une correction encore dans l'editeur
        # ferait rejouer la version d'avant, cap fois, sans que rien ne le dise.
        if not self.results.source.save():
            ErrorDialog.show_error(
                self, "Could not save the source",
                "The file you edited could not be written, so the run would "
                "use the previous version.",
                str(self.results.source.path() or ""))
            return

        python = self._require_interpreter()
        if not python:
            return

        lecteurs = self._readers_to_run() or (Reader("", 0),)
        requete = RunRequest(
            workspace=self.workspace.path, interpreter=python,
            nodeids=(nodeid,), readers=lecteurs,
            config_path=self.workspace.config_path, sequential=True,
        )

        from runner.domain.history_profile import capture_profile
        self._stress_replay_profile = capture_profile(requete)
        self._stress_collection_errors = deepcopy(self._collection_errors)
        self._run_collection_errors = deepcopy(self._collection_errors)
        self._refresh_collection_warning()
        self._stress_nodeid = nodeid
        self._stress_mode = mode
        self._stress_cap = cap
        self._stress_ran = 0
        self._stress_passed = 0
        self._stress_failed = []
        self._stress_id = history.nouvel_identifiant()
        if self._stress_previous_counts is None:
            self._stress_previous_completed = self._completed_executions()
            self._stress_previous_counts = self._run_status_counts()
        if hasattr(self, 'tree_results'):
            from dataclasses import replace
            self.tree_results.start_run(replace(requete, run_id=self._stress_id))
        self._stress_aggregate: dict[int, dict] = {}
        self._stress_readers = lecteurs
        self._stress_counts = {}
        self.stress_progress.begin(nodeid, cap, len(lecteurs), mode,
                                   not_collected=len(self._stress_collection_errors))
        self.run_header.set_repeat_context(True, bool(self._stress_previous_counts))

        self._stress_worker = StressRunWorker(
            requete, lecteurs,
            self.run_tabs.configuration_env(self, self.workspace.env) if self.run_tabs else self.workspace.env,
            mode, cap, self)
        self._stress_worker.attempt_done.connect(self._sur_tentative_stress)
        self._stress_worker.reader_started.connect(self._sur_debut_execution_stress)
        self._stress_worker.reader_done.connect(self._sur_execution_stress)
        self._stress_worker.finished_stress.connect(self._sur_fin_stress)

        self._set_status_live(self._stress_detail(mode, nodeid, 0, cap))
        self.model.set_stress_annotation(nodeid, self._stress_compact(mode, 0, cap))
        self.results.detail.show_stress_running(nodeid, mode, cap, 0, 0, 0)
        # Memes compteurs que pour un run normal (`_on_run_started`) : sans ca,
        # anneau, pastilles et barre restent figes sur le run precedent pendant
        # toute la serie. Une execution = une tentative sur un lecteur.
        self._clear_status_filter()
        self.progress.setVisible(True)
        self.progress.setRange(0, cap * len(lecteurs))
        self.remaining_pill.setVisible(False)
        self._rafraichir_compteurs()
        self._update_actions()
        if self.run_tabs:
            self.run_tabs.watch_stress(self, self._stress_worker)
        self._stress_worker.start()

    def _stress_compact(self, mode: str, ran: int, cap: int) -> str:
        """Le texte colle sur la ligne du test dans l'arbre : court expres,
        il partage la ligne avec le nom du test. Le detail complet est dans
        la barre de statut -- voir `_stress_detail`."""
        prefixe = "Stress" if mode == MODE_UNTIL_FAIL else "Run"
        return f"{prefixe} {min(ran + 1, cap)}/{cap}"

    def _stress_detail(self, mode: str, nodeid: str, ran: int, cap: int) -> str:
        court = nodeid.split("::", 1)[-1].replace("::", " › ")
        verbe = "Stress-testing" if mode == MODE_UNTIL_FAIL else "Running"
        mot = "attempt" if mode == MODE_UNTIL_FAIL else "run"
        return f"{verbe} {court} — {mot} {min(ran + 1, cap)} of {cap}"

    def _sur_debut_execution_stress(self, number, reader):
        self.stress_progress.set_current(number, reader.name or 'Test interpreter')
        if hasattr(self.model, 'set_running_test'):
            self.model.set_running_test(reader.index, self._stress_nodeid)

    def _sur_execution_stress(self, number, result):
        if hasattr(self.model, 'clear_running_reader'):
            self.model.clear_running_reader(result.reader.index)
        self.model.apply_outcome(self._stress_nodeid, result.status, result.reader.index)
        self._stress_counts[result.status] = self._stress_counts.get(result.status, 0) + 1
        self.stress_progress.update_counts(self._stress_ran, self._stress_counts)
        self.progress.setValue(sum(self._stress_counts.values()))

    def _sur_tentative_stress(self, tentative: StressAttempt) -> None:
        self._stress_ran = tentative.number
        if tentative.ok:
            self._stress_passed += 1
        else:
            self._stress_failed.append(tentative)

        # Le point sur l'arbre suit le verdict propre a CHAQUE lecteur : un
        # flaky qui ne rate que sur l'un d'eux ne doit pas se voir imputer aux
        # autres, qui ont reellement passe cette tentative.
        self._accumuler_stress(tentative)
        self.stress_progress.update_counts(self._stress_ran, self._stress_counts)

        self._set_status_live(self._stress_detail(
            self._stress_mode, self._stress_nodeid, self._stress_ran, self._stress_cap))
        self.model.set_stress_annotation(
            self._stress_nodeid,
            self._stress_compact(self._stress_mode, self._stress_ran, self._stress_cap))
        self.results.detail.show_stress_running(
            self._stress_nodeid, self._stress_mode, self._stress_cap,
            self._stress_ran, self._stress_passed, len(self._stress_failed))
        self._rafraichir_compteurs()

    def _accumuler_stress(self, tentative: StressAttempt) -> None:
        """Cumule une tentative par lecteur, sans encore rien ecrire.

        Une serie "Run N times"/"Run until it fails" est UNE operation, pas
        `cap` runs distincts : ecrire une entree d'historique a chaque
        tentative (l'ancien comportement) en laissait autant que de
        tentatives pour une seule action utilisateur. `_archiver_stress`
        n'ecrit plus qu'une fois la serie terminee, un lecteur = une entree
        -- meme principe qu'un profil qui agrege ses etapes plutot que d'en
        laisser une par pas (voir `_archiver`)."""
        for resultat in tentative.reports:
            rapport = resultat.report
            cumul = self._stress_aggregate.setdefault(resultat.reader.index, {
                "reader": resultat.reader, "duration": 0.0, "exit_code": 0,
                "counts": {}, "output": "", "junit_path": "", "failed": False,
            })
            cumul["duration"] += rapport.duration
            cumul["exit_code"] = max(cumul["exit_code"], rapport.exit_code)
            for statut, n in rapport.counts.items():
                cumul["counts"][statut] = cumul["counts"].get(statut, 0) + n
            cumul["output"] += f"\n--- attempt {tentative.number} ---\n" + rapport.output
            cumul["junit_path"] = rapport.junit_path or cumul["junit_path"]
            cumul["failed"] = cumul["failed"] or not resultat.ok

    def _archiver_stress(self) -> None:
        """Depose la serie entiere dans l'historique, un lecteur = une
        entree -- exactement comme un run normal (`_archiver`)."""
        if self.workspace is None:
            return
        # Sans origine ni nom, la serie arrivait dans History comme un vieux
        # run "Origin unknown (older run)" nomme par son identifiant brut, juste
        # apres avoir ete lancee depuis l'onglet courant.
        court = self._stress_nodeid.split("::", 1)[-1].replace("::", " › ")
        geste = ("Run until it fails" if self._stress_mode == MODE_UNTIL_FAIL
                 else "Run N times")
        nom = f"{geste} · {court} · {self._stress_ran}×"
        for cumul in self._stress_aggregate.values():
            entree = history.RunEntry(
                run_kind="repeat",
                run_name=nom,
                replay_profile=getattr(self, "_stress_replay_profile", None),
                collection_errors=deepcopy(getattr(self, '_stress_collection_errors', {})),
                id=self._stress_id,
                timestamp=time.time(),
                workspace=self.workspace.path,
                build_number=None,
                log_root=str(self.workspace.log_root),
                reader=cumul["reader"].name,
                duration=cumul["duration"],
                exit_code=cumul["exit_code"],
                counts={s.name: n for s, n in cumul["counts"].items()},
                nodeids=(self._stress_nodeid,),
                failed_nodeids=((self._stress_nodeid,) if cumul["failed"] else ()),
                junit_path=cumul["junit_path"],
            )
            self.history.add(entree, cumul["output"])

    def _sur_fin_stress(self, resume: StressSummary) -> None:
        self._stress_worker = None
        if hasattr(self.model, 'clear_running_tests'):
            self.model.clear_running_tests()
        if hasattr(self, 'tree_results'):
            self.tree_results.completed()
        nodeid = self._stress_nodeid
        court = nodeid.split("::", 1)[-1].replace("::", " › ")

        if resume.cancelled:
            compact = f"Stopped {resume.ran}/{resume.cap}"
            detail = f"Stopped — {court} — {resume.ran} of {resume.cap} runs done"
        elif resume.mode == MODE_UNTIL_FAIL and resume.failed_attempts:
            derniere = resume.failed_attempts[-1]
            compact = f"Failed {derniere.number}/{resume.cap}"
            detail = (f"Stopped — {court} failed — "
                     f"attempt {derniere.number} of {resume.cap}")
        elif resume.mode == MODE_UNTIL_FAIL:
            compact = f"Never failed ({resume.ran})"
            detail = f"Never failed — {court} — {resume.ran} of {resume.cap} attempts"
        else:
            taux = round(100 * resume.passed / resume.ran) if resume.ran else 0
            echecs = len(resume.failed_attempts)
            compact = f"{resume.ran}/{resume.cap} · {taux}%"
            detail = (f"{resume.ran} of {resume.cap} runs complete — {court} — "
                     f"{resume.passed} passed · {echecs} failed · {taux}% pass rate")

        from runner.domain.collection_state import summary as collection_summary
        collection = collection_summary(getattr(self, '_stress_collection_errors', {}))
        if collection:
            detail += ' · Collection incomplete · ' + collection
        self._set_status_idle(detail)
        self.model.set_stress_annotation(nodeid, compact)
        self.results.detail.show_stress_done(nodeid, resume)
        self.stress_progress.finish(resume)
        self._set_status_idle(self.stress_progress.summary())
        self.progress.setVisible(False)
        self.remaining_pill.setVisible(False)
        self._update_actions()
        if not resume.cancelled:
            # Meme regle qu'un run normal (`_archiver`) : une serie coupee en
            # route n'a pas fini de mesurer ce qu'elle mesure, l'archiver la
            # ferait passer pour une serie complete de `resume.cap` tentatives.
            self._archiver_stress()
            errors = [f"{result.reader.name or 'Test interpreter'}\n{issue}"
                      for attempt in resume.failed_attempts for result in attempt.reports
                      for issue in result.report.issues]
            if errors:
                for attempt in resume.failed_attempts:
                    for result in attempt.reports:
                        self.results.append_output(result.reader.index, result.report.output)
                ErrorDialog.show_diagnostics(self, "Execution error",
                    "\n\n".join(dict.fromkeys(errors)), self.results.show_output)

    def _arreter_stress(self) -> None:
        if self._stress_worker is not None:
            self._stress_worker.cancel()

    @Slot(int, int)
    def _on_selection_changed(self, coches: int, total: int) -> None:
        if self.profile_tree_button.isChecked():
            self.profile_run_tree.selection_changed()
            return
        self.selection_label.setText(f"{coches} of {total} tests selected")
        self._update_actions()

    @Slot()
    def _primary_reader_setting(self):
        from runner.domain.config_file import normaliser
        from runner.domain.workspace import CLES_READER

        def find(settings, prefix=()):
            for key, value in settings.items():
                if normaliser(key) in CLES_READER and not isinstance(value, (dict, list)):
                    return prefix + (key,), str(value or "")
            for key, value in settings.items():
                if isinstance(value, dict):
                    found = find(value, prefix + (key,))
                    if found is not None:
                        return found
            return None

        return find(self.workspace.settings or {}) if self.workspace else None

    def _refresh_primary_reader(self, busy=False):
        setting = self._primary_reader_setting()
        configured = bool(self.workspace and self.workspace.config_path and setting is not None)
        self.reader_controls.setVisible(configured)
        value = setting[1] if setting else ""
        self.reader_selector.set_context(
            self.workspace.path if configured else "",
            self._effective_interpreter() if configured else "", value,
            [reader.name for reader in self.workspace.readers] if self.workspace else ())
        collecting = self._collector is not None and self._collector.isRunning()
        self.reader_selector.setEnabled(configured and not busy and not collecting)
        self.reader_atr.set_context(
            self.workspace.path if configured else "",
            self._effective_interpreter() if configured else "",
            value if configured else "", busy=busy or collecting)
        self.reader_config_button.setEnabled(self.workspace is not None)
        if hasattr(self, "run_header"):
            self.run_header.update_environment()

    def _save_primary_reader(self, value):
        from runner.domain import config_file
        if self.workspace is None or not self.workspace.config_path:
            return
        if self.service.busy or self._stress_worker is not None:
            return
        if self.run_tabs and self.run_tabs.is_locked(self):
            return
        if self._collector is not None and self._collector.isRunning():
            return
        setting = self._primary_reader_setting()
        if setting is None:
            return
        # Do not overwrite edits waiting to be saved on the configuration page.
        if self.yaml_editor is not None and (
                self.yaml_editor._has_raw_changes() or self.yaml_editor._modifications()):
            self.reader_selector.setCurrentText(self.reader_selector._value)
            self.status_label.setText("Save YAML configuration changes before changing the reader.")
            self._show_page("yaml")
            return
        key = setting[0]
        ok, message = config_file.ecrire(Path(self.workspace.config_path), {key: value})
        if not ok:
            self.reader_selector.setCurrentText(self.reader_selector._value)
            ErrorDialog.show_error(self, "Could not save reader", message, "")
            return
        self.workspace = Workspace.load(self.workspace.path, self.workspace.config_path)
        self._refresh_primary_reader()
        self.load_workspace()

    def _on_readers_changed(self) -> None:
        """Le prochain run ne parcourra plus les memes lecteurs : le dire."""
        retenus = self._readers_to_run()
        if self._active_execution_profile is not None and not self.service.busy:
            self.profile_model.set_readers(retenus)
            self._size_reader_columns(self.profile_tree, self.profile_model)
            self._refresh_profile_selection()
            self._apply_status_filter()
        declares = self.workspace.readers if self.workspace else ()
        if len(retenus) == len(declares):
            self.status_label.setText(f"Running on all {len(declares)} readers")
        elif retenus:
            noms = ", ".join(l.short_name for l in retenus)
            self.status_label.setText(f"Running on {noms}")
        else:
            self.status_label.setText("No reader selected")
        self._update_actions()

    @Slot(int)
    def _on_reader_selected(self, index: int) -> None:
        panneau = self.sender()
        if not isinstance(panneau, ResultsPanel):
            panneau = self._visible_results()
        lecteurs = panneau._readers
        if 0 <= index < len(lecteurs):
            self.status_label.setText(f"Showing {lecteurs[index].name}")

    @Slot()
    def _open_markers(self) -> None:
        context = self._selected_run_context()
        if not context.markers.isHidden() and context.markers.isEnabled():
            context.markers.toggle_popup()

    @Slot()
    def _on_marker_filter(self) -> None:
        """Coche exactement les tests que l'expression retient.

        Un champ vide ne decoche rien : effacer le filtre pour retrouver la
        selection qu'on avait patiemment faite a la main, et la voir disparaitre,
        serait la pire des surprises.
        """
        self._show_active_filter()

        predicat = self.markers.matcher()
        if predicat is None:
            return

        retenus = [nodeid for nodeid, noms in self._markers_by_nodeid.items()
                   if predicat(frozenset(noms))]

        self.model.set_checked_nodeids(retenus)

        if retenus:
            self._reveal(retenus[0])
        self.status_label.setText(
            f"{len(retenus)} tests match “{self.markers.expression()}”"
            if retenus else f"No test matches “{self.markers.expression()}”")

    def _show_active_filter(self) -> None:
        """Rappelle le filtre en cours a cote du compte de selection.

        Le panneau se referme ; sans ce rappel, il ne resterait aucune trace de
        POURQUOI une partie de l'arbre est decochee.
        """
        expression = self.markers.expression()
        self.filter_label.setText(f'Marker filter: {expression}')
        self.filter_label.setToolTip(f"Marker filter: {expression}")
        self.filter_label.setStyleSheet(theme.faint())
        self.filter_label.setVisible(bool(expression))
        self.filter_clear.setVisible(bool(expression))

    @Slot()
    def clear_marker_filter(self) -> None:
        """Retire le filtre sans toucher a la selection qu'il a produite.

        Decocher au passage ferait perdre un choix qu'on vient peut-etre
        d'affiner a la main ; enlever l'etiquette suffit a dire que le filtre
        ne s'applique plus.
        """
        self.markers.clear()
        self._show_active_filter()
        self.status_label.setText("Marker filter cleared")

    @Slot(object)
    def filter_by_status(self, status) -> None:
        """Ne montre plus que les tests de ce statut. Recliquer rend tout.

        Le compteur et le filtre sont le meme geste : on lit « 44 failed », on
        veut voir lesquels, on clique dessus.
        """
        self._status_filter = None if self._status_filter is status else status

        for statut, pastille in self.pills.items():
            pastille.set_active(statut is self._status_filter)

        self._apply_status_filter()

        if self._status_filter is None:
            self.status_label.setText("Showing every test")
        else:
            libelle = self._status_filter.label.lower()
            self.status_label.setText(f"Showing only {libelle} tests")

    def _clear_status_filter(self) -> None:
        """Retire le filtre sans rien dire : appele quand le contexte change."""
        if self._status_filter is None:
            return
        self._status_filter = None
        for pastille in self.pills.values():
            pastille.set_active(False)
        self._apply_status_filter()

    def _apply_status_filter(self) -> None:
        """Masque les lignes qui ne menent a aucun test du statut retenu.

        Un dossier reste visible des qu'il CONTIENT un test retenu : le
        masquer couperait le chemin vers ce test, et l'arbre n'aurait plus
        de racine a montrer.
        """
        statut = self._status_filter
        tree = self._visible_test_tree()
        model = self.profile_model if tree is self.profile_tree else self.model
        if statut is None and not tree.property('statusFilterApplied'):
            return
        tree.setProperty('statusFilterApplied', statut is not None)
        readers = {reader.index for reader in model.readers} or {0}

        def garder(parent: QModelIndex) -> bool:
            visible_ici = False
            for ligne in range(model.rowCount(parent)):
                index = model.index(ligne, 0, parent)
                objet = index.internalPointer()

                if statut is None:
                    retenu = True
                    garder(index)
                elif objet.is_leaf:
                    retenu = any(objet.statuses.get(reader) is statut for reader in readers)
                else:
                    retenu = garder(index)

                tree.setRowHidden(ligne, parent, not retenu)
                visible_ici = visible_ici or retenu
            return visible_ici

        garder(QModelIndex())

        # Ce qui est masque doit rester atteignable : on ouvre les branches qui
        # menent aux tests retenus, sinon le filtre ne montre qu'une racine.
        if statut is not None:
            tree.expandAll()

    def _update_profile_status_filter(self, key: str) -> None:
        """Refresh only the changed occurrence and ancestors during a live run."""
        status = self._status_filter
        if status is None or not self.profile_tree_button.isChecked():
            return
        readers = {reader.index for reader in self.profile_model.readers} or {0}
        index = self.profile_model.index_for_nodeid(key)
        while index.isValid():
            row = index.internalPointer()
            if row.is_leaf:
                visible = any(row.statuses.get(reader) is status for reader in readers)
            else:
                visible = any(self.profile_model._group_counts.get((row, reader), {}).get(status, 0)
                              for reader in readers)
            self.profile_tree.setRowHidden(index.row(), index.parent(), not visible)
            if visible and not row.is_leaf:
                self.profile_tree.expand(index)
            index = index.parent()

    @Slot()
    def select_divergent(self) -> None:
        """Ne garde coches que les tests sur lesquels les lecteurs different.

        C'est la question qui motive un run multi-lecteur : la reponse doit
        etre a un raccourci, pas a un tri manuel.
        """
        model = self._visible_test_tree().model()
        divergents = model.divergent_nodeids()
        if not divergents:
            self.status_label.setText("Every reader agrees so far")
            return
        model.set_checked_nodeids(divergents)
        self.status_label.setText(f"{len(divergents)} tests where readers disagree")

    def _toggle_compare(self) -> None:
        courant = self._visible_results().tabs.currentWidget()
        if hasattr(courant, "toggle_compare"):
            courant.toggle_compare()

    # ----------------------------------------------------------- recherche

    @Slot(str)
    def _on_search(self, texte: str, reveal: bool = True) -> None:
        if self.profile_tree_button.isChecked():
            if self.search.scope == SCOPE_FAILURES:
                matches = self.profile_run_tree.matching_failures(texte)
                self._matches = [key for key, _ in matches]
                self.profile_run_tree.fill_failure_matches(matches)
            else:
                needle = texte.strip().casefold()
                self._matches = [key for key, (_, _, nodeid) in self.profile_model.locations.items()
                                 if needle and needle in nodeid.casefold()]
                self.failure_results.hide()
        elif self.search.scope == SCOPE_FAILURES:
            trouvailles = self._matching_failures(texte)
            self._matches = [nodeid for nodeid, _ in trouvailles]
            self._remplir_resultats_echecs(trouvailles, texte)
        else:
            self._matches = self.model.matching_nodeids(texte)
            self.failure_results.setVisible(False)

        self._match_index = 0 if self._matches else -1
        if self._matches and reveal:
            self._reveal_search_match(self._matches[0])
        self.search.set_matches(self._match_index + 1, len(self._matches))

    def _on_search_scope_changed(self, scope: str) -> None:
        # `field.clear()` ne redeclenche pas `_on_search` si le champ etait
        # deja vide (aucun texte a supprimer) : sans cette remise a plat, un
        # changement de portee a vide laisserait les resultats de l'autre.
        self._matches = []
        self._match_index = -1
        self.search.set_matches(0, 0)
        self.failure_results.clear()
        self.failure_results.setVisible(False)

    def _matching_failures(self, texte: str) -> list[tuple[str, object]]:
        """Nodeids dont la trace d'echec CONNUE contient `texte`.

        Cherche dans les traces deja extraites pour l'affichage (voir
        `ResultsPanel.failure_for`), pas en relisant la sortie brute a
        chaque frappe.
        """
        aiguille = texte.strip().lower()
        if not aiguille:
            return []
        lecteurs = self.model.readers or (Reader("", 0),)
        trouvailles: list[tuple[str, object]] = []
        for nodeid in self.model.nodeids():
            for lecteur in lecteurs:
                echec = self.results.failure_for(nodeid, lecteur.index)
                if echec is not None and aiguille in echec.body.lower():
                    trouvailles.append((nodeid, echec))
                    break
        return trouvailles

    def _remplir_resultats_echecs(self, trouvailles: list, texte: str) -> None:
        self.failure_results.clear()
        if not texte.strip():
            self.failure_results.setVisible(False)
            return
        if not trouvailles:
            self.failure_results.setVisible(True)
            vide = QListWidgetItem("No failure output matches this search.")
            vide.setFlags(Qt.NoItemFlags)
            self.failure_results.addItem(vide)
            return

        self.failure_results.setVisible(True)
        for nodeid, echec in trouvailles:
            court = nodeid.split("::", 1)[-1].replace("::", " › ")
            extrait = self._extrait_correspondant(echec.body, texte)
            item = QListWidgetItem(f"{court}\n{extrait}" if extrait else court)
            item.setData(Qt.UserRole, nodeid)
            item.setToolTip(nodeid)
            self.failure_results.addItem(item)

    def _extrait_correspondant(self, corps: str, texte: str) -> str:
        """La premiere ligne de la trace qui contient `texte`, tronquee.

        C'est ce qui permet de juger un resultat SANS y sauter d'abord : la
        ligne qui a matche, pas tout le pave de trace.
        """
        aiguille = texte.strip().lower()
        for ligne in corps.splitlines():
            if aiguille in ligne.lower():
                propre = ligne.strip()
                return propre if len(propre) <= 120 else propre[:117] + "…"
        return ""

    def _sur_resultat_echec_clique(self, item: QListWidgetItem) -> None:
        nodeid = item.data(Qt.UserRole)
        if not nodeid:
            return
        self._match_index = self._matches.index(nodeid) if nodeid in self._matches else -1
        self._reveal_search_match(nodeid)
        self.search.set_matches(self._match_index + 1, len(self._matches))

    def _goto_match(self, pas: int) -> None:
        if not self._matches:
            return
        self._match_index = (self._match_index + pas) % len(self._matches)
        self._reveal_search_match(self._matches[self._match_index])
        self.search.set_matches(self._match_index + 1, len(self._matches))

    def _visible_test_tree(self):
        return self.profile_tree if self.profile_tree_button.isChecked() else self.tree

    def _visible_results(self):
        return self.profile_results if self.profile_tree_button.isChecked() else self.results

    def _reveal_search_match(self, key: str) -> None:
        if not self.profile_tree_button.isChecked():
            self._reveal(key)
            return
        index = self.profile_model.index_for_nodeid(key)
        if not index.isValid():
            return
        parent = index.parent()
        while parent.isValid():
            self.profile_tree.expand(parent)
            parent = parent.parent()
        self.profile_tree.setCurrentIndex(index)
        self.profile_tree.scrollTo(index, QAbstractItemView.PositionAtCenter)

    def _reveal(self, nodeid: str) -> None:
        index = self.model.index_for_nodeid(nodeid)
        if not index.isValid():
            return
        parent = index.parent()
        while parent.isValid():
            self.tree.expand(parent)
            parent = parent.parent()
        self.tree.setCurrentIndex(index)
        self.tree.scrollTo(index, QAbstractItemView.PositionAtCenter)

    # =====================================================================
    # Etat des actions, persistance
    # =====================================================================

    def _update_actions(self) -> None:
        charge = self.workspace is not None
        # Un stress-test occupe l'interpreteur tout autant qu'un run normal :
        # Run / Re-run doivent s'eteindre pendant qu'il tourne, sous peine de
        # deux processus pytest qui se marchent dessus. Stop les couvre tous
        # les deux desormais -- `stop_run()` sait lequel des deux arreter.
        occupe = self.service.busy or self._stress_worker is not None
        self._refresh_primary_reader(occupe or bool(self.run_tabs and self.run_tabs.busy))
        self.run_name_button.setEnabled(not occupe)
        self.run_name_edit.setEnabled(not occupe)
        coches, _ = self._visible_test_tree().model().counts()

        # Tout decocher dans la barre des lecteurs ne laisse rien a parcourir.
        # Le bouton s'eteint plutot que de repondre par une boite de dialogue :
        # la cause est a l'ecran, juste au-dessus.
        cible = not charge or bool(self._readers_to_run()) or not self.workspace.readers

        # Un profil charge a sa propre sequence, deja validee (au moins un
        # pas) -- elle ne depend pas des cases cochees dans l'arbre. Ne
        # regarder que `coches` laissait "Run profile" grise des qu'on
        # chargeait un profil sans AUSSI cocher a la main les memes tests
        # dans l'arbre : le profil s'affichait, rien ne pouvait le lancer.
        a_lancer = coches > 0 and (self._active_execution_profile is not None if self.profile_tree_button.isChecked() else True)
        self.profile_picker.setEnabled(not occupe)
        self.profile_tree_button.setEnabled(not occupe or self._running_execution_profile is not None)
        self.profile_picker.setToolTip('Profile selection is locked while a run is active.' if occupe else 'Choose a saved execution profile')
        ready = self._workspace_ready() and self._effective_interpreter() != self._unusable_interpreter
        self.run_button.setEnabled(charge and a_lancer and not occupe and cible and ready)
        self.stop_button.setEnabled(occupe)
        self.pause_button.setEnabled(self.service.busy and not self.service._stopping)
        self.launch_stack.setCurrentWidget(
            self.pause_button if self.service.busy else self.run_button)
        self.act_run.setEnabled(self.run_button.isEnabled())
        self.act_stop.setEnabled(occupe)
        rejouable = (charge and not occupe and cible and ready
                     and bool(self.profile_run_tree.failed_keys() if self.profile_tree_button.isChecked()
                              else self.model.failed_nodeids(include_not_run=True)))
        self.act_rerun.setEnabled(rejouable)
        self.rerun_button.setEnabled(rejouable)
        self.rerun_button.setText("Re-run incomplete" if self._run_status_counts().get(Status.NOT_RUN) else "Re-run failed")
        self.act_diverge.setEnabled(len(self.model.readers) > 1)
        # Sans YAML detecte, le meme bouton permet d'en CHOISIR un dans un
        # sous-dossier. Le griser empechait precisement de reparer ce cas.
        editable = charge
        self.act_config.setEnabled(editable)
        markers_editable = (charge and not occupe and not self.profile_tree_button.isChecked()
                            and not (self.run_tabs and self.run_tabs.is_locked(self)))
        self.markers.setEnabled(markers_editable)
        self.filter_clear.setEnabled(markers_editable)
        self.act_markers.setEnabled(markers_editable and not self.markers.isHidden())
        if not markers_editable:
            self.markers.popup.hide()
        self.config_button.setEnabled(editable)
        self.workspace_config_button.setEnabled(editable)
        if self.run_tabs:
            self.run_tabs.apply_context_actions(self)
            self.run_tabs.refresh_labels()
        if charge and not ready:
            self.run_button.setToolTip('Check Python Environment before running tests'
                if self._effective_interpreter() == self._unusable_interpreter else
                'Collect this folder before running tests')
        if hasattr(self, 'tree_results'):
            self.tree_results.refresh()

    def _restore(self) -> None:
        geometrie = self.settings.value(K_GEOMETRY)
        if geometrie is not None:
            self.restoreGeometry(geometrie)
        etat = self.settings.value(K_STATE)
        if etat is not None:
            self.restoreState(etat)
        tailles = self.settings.value(K_SPLIT_MAIN)
        if tailles is not None:
            self.split.restoreState(tailles)

        recents = self.settings.value(K_RECENT, [], type=list)
        self.workspace_combo.addItems(recents)
        dernier = self.settings.value(K_LAST, "", type=str)
        if dernier:
            self.workspace_combo.setCurrentText(dernier)

        colonnes = self.settings.value(K_TREE_COLS)
        if colonnes is not None:
            self.tree.header().restoreState(colonnes)
            # Older saved layouts used stretched/fixed sections. Keep their
            # widths, while enabling manual resizing after restoration.
            self.tree.header().setStretchLastSection(False)
            self.tree.header().setSectionResizeMode(QHeaderView.Interactive)
            # L'etat sauve date parfois d'un autre nombre de colonnes : les
            # largeurs retenues par colonne et l'affichage de Duration priment.
            self.tree_columns.reapply()

        self._interpreter_override = self.settings.value(K_INTERPRETER, "", type=str)
        self.apply_theme(self.settings.value(K_THEME, "dark", type=str))
        self._set_sidebar_collapsed(
            self.settings.value(K_SIDEBAR_COLLAPSED, False, type=bool),
            animate=False)
        self._refresh_interpreter_alert()

    def closeEvent(self, event) -> None:
        tree_worker = getattr(getattr(getattr(self, 'tree_results', None), 'exporter', None), 'worker', None)
        if self._run_host is None and tree_worker is not None and tree_worker.isRunning():
            if not getattr(self, '_close_after_tree_export', False):
                self._close_after_tree_export = True
                def close_after_tree_export():
                    self._close_after_tree_export = False
                    self.close()
                tree_worker.finished.connect(close_after_tree_export)
            event.ignore()
            return
        # Meme garde pour l'export Excel d'une qualification : detruire un
        # QThread encore en cours fait planter l'application.
        export_worker = getattr(getattr(self, 'qualification_page', None), 'export_worker', None)
        if self._run_host is None and export_worker is not None and export_worker.isRunning():
            if not getattr(self, '_close_after_qualification_export', False):
                self._close_after_qualification_export = True
                def close_after_qualification_export():
                    self._close_after_qualification_export = False
                    self.close()
                export_worker.finished.connect(close_after_qualification_export)
            event.ignore()
            return
        report_worker = getattr(getattr(self, 'history_dashboard', None), '_report_export_worker', None)
        if self._run_host is None and report_worker is not None and report_worker.isRunning():
            if not getattr(self, '_close_after_report', False):
                self._close_after_report = True
                def close_after_export():
                    self._close_after_report = False
                    self.close()
                report_worker.finished.connect(close_after_export)
            event.ignore()
            return
        if self._run_host is None and self.run_tabs and not self.run_tabs.shutdown():
            event.ignore()
            return
        if hasattr(self, "preferences"):
            self.preferences.shutdown()
        self.reader_selector.stop_discovery()
        self.reader_atr.release()
        self.results.source.save()
        self.python_editor.wait_for_probe()
        self.settings.setValue(K_GEOMETRY, self.saveGeometry())
        self.settings.setValue(K_STATE, self.saveState())
        self.settings.setValue(K_SPLIT_MAIN, self.split.saveState())
        self.settings.setValue(K_TREE_COLS, self.tree.header().saveState())

        if self.service.busy:
            self.service.cancel()
            self.service.wait(3000)
        if self._stress_worker is not None:
            self._stress_worker.cancel()
            self._stress_worker.wait(3000)
        self.results.close_comparison()
        self.profile_results.close_comparison()
        super().closeEvent(event)
