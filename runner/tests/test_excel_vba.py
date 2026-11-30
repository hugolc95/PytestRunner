"""Verifier la vraie source embarquee, pas seulement la presence d'un .bin."""
from pathlib import Path
import struct

import pytest

olefile = pytest.importorskip('olefile')
ASSETS = Path(__file__).resolve().parents[1] / 'report_assets'


def unpack_source(data):
    """Lecteur independant des blocs bruts/litteraux MS-OVBA de cet artefact."""
    assert data[0] == 1
    position, output = 1, bytearray()
    while position < len(data):
        header, = struct.unpack_from('<H', data, position)
        assert (header >> 12) & 7 == 3
        end = position + (header & 4095) + 3
        assert end <= len(data)
        position += 2
        if not header & 0x8000:
            assert end - position == 4096
            output.extend(data[position:end])
            position = end
        else:
            while position < end:
                # Le generateur n'utilise aucun jeton de copie arriere.
                assert data[position] == 0
                position += 1
                count = min(8, end - position)
                output.extend(data[position:position + count])
                position += count
    return output.decode('cp1252').replace('\r\n', '\n').rstrip()


def test_embedded_comparison_source_roundtrips_beyond_4096_bytes():
    with olefile.OleFileIO(ASSETS / 'comparison_vba.bin') as project:
        source = unpack_source(project.openstream(['VBA', 'Comparison']).read())
    expected = (ASSETS / 'vba/Comparison.bas').read_text().rstrip()
    assert len(expected) > 4096  # Regression du compresseur sur le second bloc.
    assert source == expected
    assert 'positions.Exists' in source


def test_workbook_callbacks_and_clean_portable_project_are_embedded():
    with olefile.OleFileIO(ASSETS / 'comparison_vba.bin') as project:
        source = unpack_source(project.openstream(['VBA', 'ThisWorkbook']).read())
        view = project.openstream(['VBA', '_VBA_PROJECT']).read()
        assert view[:4] == bytes.fromhex('cc61ffff')
        assert len(view) == 7
        assert not any('__SRP' in '/'.join(name) for name in project.listdir())
    expected = (ASSETS / 'vba/ThisWorkbook.cls').read_text().split('Option Explicit', 1)[1].strip()
    assert expected in source
    assert 'Workbook_Open' in source and 'Workbook_SheetChange' in source
