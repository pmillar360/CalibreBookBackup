from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parent
output = root / 'dist' / 'BookBackup.zip'
output.parent.mkdir(exist_ok=True)
with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
    archive.writestr('plugin-import-name-cloud_sync.txt', '')
    for source in sorted((root / 'plugin').glob('*.py')):
        archive.write(source, source.name)
print(output)
