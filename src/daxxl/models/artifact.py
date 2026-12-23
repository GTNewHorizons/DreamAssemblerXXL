import re
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, StrictStr, conint, validator

from daxxl.models.base import GTNHBaseModel

Platform = Literal["curseforge", "modrinth"]
Algorithm = Literal["md5", "sha1", "sha256", "sha512"]
HEX_LENGTH = {"md5": 32, "sha1": 40, "sha256": 64, "sha512": 128}
REPOSITORY = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
if TYPE_CHECKING:
    PositiveID = int
else:
    PositiveID = conint(strict=True, gt=0)


def github_repo(url: str | None) -> str | None:
    parsed = urlsplit(url or "")
    repo = parsed.path.strip("/")
    return repo if parsed.scheme == "https" and parsed.netloc == "github.com" and re.fullmatch(REPOSITORY, repo) else None


def valid_digest(value: str, algorithm: Algorithm) -> str:
    if not re.fullmatch(rf"[a-f0-9]{{{HEX_LENGTH[algorithm]}}}", value):
        raise ValueError(f"Invalid {algorithm} digest")
    return value


class ArtifactModel(GTNHBaseModel):
    class Config(GTNHBaseModel.Config):
        extra = "forbid"


class GitHubTracking(ArtifactModel):
    type: Literal["github"] = "github"
    repo: StrictStr

    @validator("repo")
    def check_repo(cls, value: str) -> str:
        if not re.fullmatch(REPOSITORY, value) or value.split("/")[1] in {".", ".."}:
            raise ValueError("Expected GitHub owner/repo")
        return value


class CFFile(ArtifactModel):
    project_id: PositiveID | None = None
    file_id: PositiveID | None = None


class MRFile(ArtifactModel):
    project_id: StrictStr | None = None
    version_id: StrictStr | None = None
    filename: StrictStr | None = None


class URLs(ArtifactModel):
    download_url: StrictStr | None = None
    browser_download_url: StrictStr | None = None
    digests: dict[Algorithm, StrictStr] = Field(default_factory=dict)

    @validator("digests")
    def check_digests(cls, values: dict[Algorithm, str]) -> dict[Algorithm, str]:
        return {algorithm: valid_digest(value, algorithm) for algorithm, value in values.items()}


class GitHubOrigin(URLs):
    type: Literal["github"] = "github"
    repo: StrictStr
    asset_id: PositiveID | None = None

    _check_repo = validator("repo", allow_reuse=True)(GitHubTracking.check_repo)


class CurseForgeOrigin(URLs, CFFile):
    type: Literal["curseforge"] = "curseforge"


class ModrinthOrigin(URLs, MRFile):
    type: Literal["modrinth"] = "modrinth"


class ExternalOrigin(URLs):
    type: Literal["external"] = "external"


class ExternalMirror(ArtifactModel):
    url: StrictStr
    sha256: StrictStr | None = None

    @validator("url")
    def check_url(cls, url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None or any(char.isspace() for char in url):
            raise ValueError("Use a direct HTTPS URL without credentials")
        _ = parsed.port  # Access validates the port's syntax and range.
        return url

    @property
    def url_error(self) -> str | None:
        try:
            self.check_url(self.url)
        except ValueError as error:
            return str(error)
        return None

    @validator("sha256")
    def check_sha256(cls, value: str | None) -> str | None:
        return valid_digest(value, "sha256") if value is not None else None


Origin = Annotated[GitHubOrigin | CurseForgeOrigin | ModrinthOrigin | ExternalOrigin, Field(discriminator="type")]


class ApprovedDifference(ArtifactModel):
    sha256: StrictStr
    reason: StrictStr

    @validator("sha256")
    def check_sha256(cls, value: str) -> str:
        return valid_digest(value, "sha256")

    @validator("reason")
    def check_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A reason is required to approve a different JAR")
        return value


class CurseForgeFile(URLs, CFFile):
    approved_difference: ApprovedDifference | None = None


class ModrinthFileReference(URLs, MRFile):
    approved_difference: ApprovedDifference | None = None


class PlatformFiles(ArtifactModel):
    curseforge: CurseForgeFile | None = None
    modrinth: ModrinthFileReference | None = None
