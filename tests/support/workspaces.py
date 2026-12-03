import io
import tarfile
from unittest.mock import Mock


def archive_bytes(extra=None):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        root = tarfile.TarInfo(".")
        root.type, root.mode, root.uid, root.gid = tarfile.DIRTYPE, 0o750, 1001, 1001
        archive.addfile(root)
        file = tarfile.TarInfo("./売上.txt")
        file.mode, file.uid, file.gid, file.size = 0o640, 1001, 1001, 5
        archive.addfile(file, io.BytesIO(b"sales"))
        if extra is not None:
            archive.addfile(extra)
    return output.getvalue()


def source_for(data):
    return Mock(id="legacy-desktop", get_archive=Mock(return_value=(iter([data]), {})))
