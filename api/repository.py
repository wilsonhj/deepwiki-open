import hashlib
import os
import shutil
import subprocess
from functools import wraps
from collections.abc import Callable
from urllib.parse import quote, urlparse, urlunparse

from git import Repo as GitRepo, GIT_OK, GitCommandError

from api.logger import get_logger
from api.utils import deepwiki_root

logger = get_logger(__name__)


CLONE_REPO_ROOT = os.path.join(deepwiki_root(), "repo")

# Vector-store pickles live beside the clone root, not inside it. Nesting them
# under CLONE_REPO_ROOT let a repository literally named "databases" be cloned
# straight over the directory holding every pickle we later feed to pickle.load.
REPO_DB_ROOT = os.path.join(deepwiki_root(), "databases")


def local_repo_roots() -> list[str]:
    """Operator-approved roots under which `type=local` repositories may live.

    Empty by default: a network-facing service must not treat a client-supplied
    filesystem path as a repository. Set DEEPWIKI_LOCAL_REPO_ROOTS (os.pathsep
    separated) to opt back in.
    """
    raw = os.environ.get("DEEPWIKI_LOCAL_REPO_ROOTS", "")
    return [os.path.realpath(p) for p in raw.split(os.pathsep) if p.strip()]


def path_within(path: str, root: str) -> bool:
    """True when `path` resolves to `root` or something beneath it."""
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _url_digest(repo_url: str) -> str:
    """Stable short digest of the *whole* URL, host included."""
    normalized = repo_url.strip().rstrip("/").removesuffix(".git").lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def _exception_cleanup(func: Callable) -> Callable:
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (subprocess.CalledProcessError, GitCommandError) as e:
            err_msg: str | bytes = e.stderr
            if isinstance(err_msg, bytes):
                err_msg = err_msg.decode("utf-8")
            token = kwargs.get("access_token", None)
            if token:
                token_mask = "***TOKEN***"
                err_msg = err_msg.replace(token, token_mask)
                encoded_token = quote(token, safe="")
                err_msg = err_msg.replace(encoded_token, token_mask)
            raise ValueError(err_msg)

    return wrapper


@_exception_cleanup
def _clone_from_gitlab(
    remote_url: str,
    local_path: str,
    *,
    access_token: str | None = None,
    **kwargs,
) -> GitRepo:
    if access_token:
        parsed = urlparse(remote_url)
        access_token = quote(access_token, safe="")

        remote_url = urlunparse(
            (
                parsed.scheme,
                f"oauth2:{access_token}@{parsed.netloc}",
                parsed.path,
                "",
                "",
                "",
            )
        )
    return GitRepo.clone_from(url=remote_url, to_path=local_path, **kwargs)


@_exception_cleanup
def _clone_from_github(
    remote_url: str,
    local_path: str,
    *,
    access_token: str | None = None,
    **kwargs,
) -> GitRepo:
    if access_token:
        parsed = urlparse(remote_url)

        remote_url = urlunparse(
            (
                parsed.scheme,
                f"{access_token}@{parsed.netloc}",
                parsed.path,
                "",
                "",
                "",
            )
        )
    return GitRepo.clone_from(url=remote_url, to_path=local_path, **kwargs)


@_exception_cleanup
def _clone_from_bitbucket(
    remote_url: str,
    local_path: str,
    *,
    access_token: str | None = None,
    **kwargs,
) -> GitRepo:
    if access_token:
        parsed = urlparse(remote_url)
        # Bitbucket has two token formats with different auth schemes:
        #   - HTTP access tokens (prefix "ATCTT") use x-bitbucket-api-token-auth
        #   - App passwords (deprecated, EOL June 2026) use x-token-auth
        # Detect by token prefix so existing app password users keep working.
        auth_scheme = (
            "x-bitbucket-api-token-auth"
            if access_token.startswith("ATCTT")
            else "x-token-auth"
        )
        access_token = quote(access_token, safe="")

        remote_url = urlunparse(
            (
                parsed.scheme,
                f"{auth_scheme}:{access_token}@{parsed.netloc}",
                parsed.path,
                "",
                "",
                "",
            )
        )
    return GitRepo.clone_from(url=remote_url, to_path=local_path, **kwargs)


def _path_is_url(path: str) -> bool:
    """Check if the given path is a URL, or local path string.

    Parameters
    ----------
    path: str
        The path to be checked

    Returns
    -------
    bool. True if is a URL, False otherwise
    """
    try:
        result = urlparse(path)
        return result.scheme in {"http", "https", "ftp"} and bool(result.netloc)
    except Exception:
        return False


class Repo:
    def __init__(
        self,
        repo_url: str,
        repo_type: str | None,
        root_path: str = CLONE_REPO_ROOT,
        access_token: str | None = None,
    ):
        """

        Parameters
        ----------
        repo_url
        repo_type
        root_path
        access_token : str, optional
            The access token to use when cloning repository from a private git service.
        """
        self.repo_url = repo_url
        self.repo_type = repo_type

        os.makedirs(root_path, exist_ok=True)
        self.root_path = root_path
        self.access_token = access_token

    @property
    def name(self):
        return self._extract_repo_name(self.repo_url, repo_type=self.repo_type)

    @property
    def is_local(self) -> bool:
        return not _path_is_url(self.repo_url)

    @staticmethod
    def _extract_repo_name(repo_url: str, repo_type: str | None) -> str:
        if _path_is_url(repo_url):
            url_parts = repo_url.rstrip("/").split("/")
            if repo_type in ["github", "gitlab", "bitbucket"] and len(url_parts) >= 5:
                # GitHub URL format: https://github.com/owner/repo
                # GitLab URL format: https://gitlab.com/owner/repo or https://gitlab.com/group/subgroup/repo
                # Bitbucket URL format: https://bitbucket.org/owner/repo
                owner = url_parts[-2]
                repo = url_parts[-1].removesuffix(".git")  # removesuffix, not replace: "acme.github.io" must not become "acmehub.io"
                repo_name = f"{owner}_{repo}"
            else:
                repo_name = url_parts[-1].removesuffix(".git")
        else:
            # This is a local repository
            repo_name = os.path.basename(repo_url)
        return repo_name

    @property
    def dir_name(self) -> str:
        """On-disk directory name for a cloned repository.

        `name` alone is ambiguous — it is built from the last two URL segments
        with the host discarded, so https://evil.com/facebook/react and
        https://github.com/facebook/react both yield "facebook_react" and the
        first one indexed wins for everyone. The digest binds the directory to
        the full URL.
        """
        return f"{self.name}-{_url_digest(self.repo_url)}"

    def download(self, force: bool = False) -> None:
        # A local repository is never cloned, whatever `force` says.
        if not self.is_local and (force or not self.downloaded):
            if force and os.path.exists(self.save_path) and os.listdir(self.save_path):
                # Without this, force=True either silently reused the stale clone
                # or failed because the target directory was not empty.
                if not path_within(self.save_path, self.root_path):
                    raise ValueError(f"Refusing to remove path outside clone root: {self.save_path}")
                logger.info("force=True, removing existing clone at %s", self.save_path)
                shutil.rmtree(self.save_path)
            os.makedirs(self.save_path, exist_ok=True)

            if not GIT_OK:
                raise RuntimeError("Missing `git` in current environment")

            kwargs = {
                "remote_url": self.repo_url,
                "local_path": self.save_path,
                "access_token": self.access_token,
                "multi_options": ["--depth=1", "--single-branch"],
            }

            if self.repo_type == "github":
                _clone_from_github(**kwargs)

            elif self.repo_type == "gitlab":
                _clone_from_gitlab(**kwargs)

            elif self.repo_type == "bitbucket":
                _clone_from_bitbucket(**kwargs)
            else:
                raise NotImplementedError(f"Unknown repo type: {self.repo_type}")

            logger.info("Repository %s cloned successfully", self.name)

    @property
    def save_path(self) -> str:
        if self.is_local:
            resolved = os.path.realpath(self.repo_url)
            roots = local_repo_roots()
            if not any(path_within(resolved, root) for root in roots):
                raise ValueError(
                    "Local repository paths are not allowed. Set "
                    "DEEPWIKI_LOCAL_REPO_ROOTS to the directories that may be "
                    "indexed."
                )
            return resolved
        return os.path.join(self.root_path, self.dir_name)

    @property
    def downloaded(self) -> bool:
        return os.path.exists(self.save_path) and bool(os.listdir(self.save_path))

    def __repr__(self) -> str:
        return f"{self.repo_type}: {self.name}"
