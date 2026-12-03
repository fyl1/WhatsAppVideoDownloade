from pathlib import Path
import sys

APP_NAME = "WhatsApp Video Downloader"
VERSION = "1.8.22"


def write_version_resource(path):
    version_tuple = (*map(int, VERSION.split(".")), 0)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""
VSVersionInfo(
    ffi=FixedFileInfo(
        filevers={version_tuple}, prodvers={version_tuple},
        mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)
    ),
    kids=[
        StringFileInfo([StringTable('040904b0', [
            StringStruct('FileDescription', {APP_NAME!r}),
            StringStruct('FileVersion', {VERSION!r}),
            StringStruct('OriginalFilename', 'WhatsAppVideoDownloader.exe'),
            StringStruct('ProductName', {APP_NAME!r}),
            StringStruct('ProductVersion', {VERSION!r})
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])
    ]
)
""".lstrip(), encoding="utf-8")


if __name__ == "__main__":
    write_version_resource(sys.argv[1])
