from io import BytesIO
from zipfile import ZipFile, ZipInfo

import pytest


@pytest.fixture
def jar_bytes():
    def create(content=b"fixture"):
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr(ZipInfo("fixture.txt"), content)
        return output.getvalue()

    return create
