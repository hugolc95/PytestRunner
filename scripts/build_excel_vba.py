"""Compile les sources auditable du .xlsm ; outil de build uniquement.

Dependances : ms-ovba==0.0.1, ms-cfb==0.0.6, ms-ovba-compression==1.0.1,
ms-ovba-crypto==2.0.1. Aucune installation d'Excel n'est necessaire ici.
"""
from pathlib import Path
import os
import tempfile
import uuid
import struct

from ms_ovba.vbaProject import VbaProject
from ms_ovba.Models.Entities.doc_module import DocModule
from ms_ovba.Models.Entities.std_module import StdModule
from ms_ovba.Models.Entities.reference import Reference
from ms_ovba.Models.Entities.reference_registered import ReferenceRegistered
from ms_ovba.Models.Fields.libid_reference import LibidReference
from ms_ovba.Models.Fields.idSizeField import IdSizeField
from ms_ovba.Views import project_ole_file
from ms_ovba.Views.dirStream import DirStream

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'runner/report_assets'


class PortableDirStream(DirStream):
    def _load_information(self):
        records = super()._load_information()
        records[0] = IdSizeField(1, 4, 1)
        return records

    def write_file(self):
        Path('dir.bin').write_bytes(source_container(self.to_bytes()))


def source_container(data, text=False):
    """MS-OVBA : blocs bruts de 4096 octets, dernier bloc de litteraux.

    Le compresseur ms-ovba-compression 1.0.1 produit des references invalides
    au passage de 4096 octets. Les blocs bruts evitent ce defaut ; le dernier
    petit bloc n'utilise que des litteraux, sans reference arriere.
    """
    output = bytearray(b'\x01')
    for offset in range(0, len(data), 4096):
        chunk = data[offset:offset + 4096]
        if len(chunk) > 3640:
            if len(chunk) < 4096:
                if not text:
                    raise ValueError('The metadata needs a shorter final compression block.')
                missing = 4096 - len(chunk)
                chunk += b'\r\n' * (missing // 2) + b' ' * (missing % 2)
            output.extend(struct.pack('<H', 0x3FFF))
            output.extend(chunk)
        else:
            literals = b''.join(b'\x00' + chunk[i:i + 8] for i in range(0, len(chunk), 8))
            output.extend(struct.pack('<H', 0xB000 | (len(literals) - 1)))
            output.extend(literals)
    return bytes(output)


class PortableSource:
    def write_file(self):
        Path(self.bin_path).write_bytes(source_container(Path(self._file_path + '.new').read_bytes(), text=True))


class PortableDocModule(PortableSource, DocModule):
    pass


class PortableStdModule(PortableSource, StdModule):
    pass


def build():
    project = VbaProject()
    project.project_id = '{412A138C-B7E8-4AFA-9762-8B4F8A842A28}'
    project.include_projectwm()
    for name, guid, version, path, description in (
        ('stdole', '00020430-0000-0000-C000-000000000046', '2.0', r'C:\Windows\System32\stdole2.tlb', 'OLE Automation'),
        ('Excel', '00020813-0000-0000-C000-000000000046', '1.9', r'C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE', 'Microsoft Excel 16.0 Object Library'),
    ):
        ref = LibidReference(uuid.UUID(guid), version, '0', path, description)
        project.add_reference(Reference(ReferenceRegistered(ref), name))
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            for name in ('ThisWorkbook', 'SummarySheet', 'GroupsSheet', 'MetaSheet', 'SourceDataSheet', 'KeysSheet'):
                path = Path(name + '.cls')
                if name == 'ThisWorkbook':
                    code = (ASSETS / 'vba/ThisWorkbook.cls').read_text()
                    guid = '00020819-0000-0000-C000-000000000046'
                else:
                    code = ('VERSION 1.0 CLASS\nBEGIN\n  MultiUse = -1\nEND\n'
                            f'Attribute VB_Name = "{name}"\nAttribute VB_PredeclaredId = True\n')
                    guid = '00020820-0000-0000-C000-000000000046'
                path.write_text(code, encoding='ascii')
                module = PortableDocModule(name)
                module.add_guid(uuid.UUID(guid))
                module.add_file(str(path))
                module.normalize_file()
                project.add_module(module)
            path = Path('Comparison.bas')
            path.write_text((ASSETS / 'vba/Comparison.bas').read_text(), encoding='ascii')
            module = PortableStdModule('Comparison'); module.add_file(str(path)); module.normalize_file()
            project.add_module(module)
            # Sans cache compile : Office 2016 recompile la source portable,
            # sur Excel 32 comme 64 bits (MS-OVBA Version = 0xFFFF).
            project_ole_file.DirStream = PortableDirStream
            project_ole_file.ProjectOleFile.write_file(project)
            (ASSETS / 'comparison_vba.bin').write_bytes(Path('vbaProject.bin').read_bytes())
        finally:
            os.chdir(previous)


if __name__ == '__main__':
    build()
