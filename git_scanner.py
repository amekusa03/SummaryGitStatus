"""
Git repository scanner and status parser.
Provides functions to discover Git repositories in a directory tree and inspect their status.
"""

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Set
from concurrent.futures import ThreadPoolExecutor, as_completed

@dataclass
class RepoStatus:
    name: str
    path: str
    branch: str = "Unknown"
    upstream: Optional[str] = None
    ahead: int = 0
    behind: int = 0
    staged: int = 0
    unstaged: int = 0
    untracked: int = 0
    conflicts: int = 0
    stash_count: int = 0
    is_clean: bool = True
    last_commit_hash: str = ""
    last_commit_msg: str = ""
    last_commit_date: str = ""
    last_commit_author: str = ""
    github_repo: Optional[str] = None
    open_issues: Optional[int] = None
    is_archived: Optional[bool] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


DEFAULT_EXCLUDE_DIRS = {
    "node_modules", ".venv", "venv", "__pycache__", 
    "target", "build", "dist", ".idea", ".vscode", "vendor", ".cache"
}


def find_git_repos(root_dir: str, max_depth: int = 4, exclude_dirs: Optional[Set[str]] = None) -> List[str]:
    """
    Recursively find all Git repository directories under root_dir up to max_depth.
    """
    if exclude_dirs is None:
        exclude_dirs = DEFAULT_EXCLUDE_DIRS

    root_dir = os.path.abspath(root_dir)
    git_repo_paths = []

    if not os.path.exists(root_dir) or not os.path.isdir(root_dir):
        return []

    # Check if root_dir itself is a git repo
    if os.path.exists(os.path.join(root_dir, ".git")):
        return [root_dir]

    root_depth = root_dir.rstrip(os.sep).count(os.sep)

    for current_dir, dirs, _ in os.walk(root_dir, topdown=True):
        cur_depth = current_dir.rstrip(os.sep).count(os.sep) - root_depth

        if ".git" in dirs:
            git_repo_paths.append(current_dir)
            dirs.clear()
            continue

        # Prune excluded directories
        dirs[:] = [d for d in dirs if d not in exclude_dirs]

        if cur_depth >= max_depth:
            dirs.clear()

    return sorted(git_repo_paths)


def get_repo_status(repo_path: str) -> RepoStatus:
    """
    Get detailed Git status of a single repository path.
    """
    repo_name = os.path.basename(os.path.normpath(repo_path))
    status = RepoStatus(name=repo_name, path=repo_path)

    if not os.path.isdir(repo_path):
        status.error = "Directory does not exist"
        return status

    # 1. Parse porcelain v2 status
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain=v2", "-b"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace"
        )
        if res.returncode != 0:
            status.error = res.stderr.strip() or "Not a git repository"
            return status

        lines = res.stdout.splitlines()
        staged = 0
        unstaged = 0
        untracked = 0
        conflicts = 0

        for line in lines:
            if line.startswith("# branch.head "):
                status.branch = line.split(" ", 2)[2].strip()
                if status.branch == "(detached)":
                    status.branch = "HEAD (detached)"
            elif line.startswith("# branch.upstream "):
                status.upstream = line.split(" ", 2)[2].strip()
            elif line.startswith("# branch.ab "):
                parts = line.split()
                if len(parts) >= 4:
                    status.ahead = int(parts[2].lstrip("+"))
                    status.behind = int(parts[3].lstrip("-"))
            elif line.startswith("1 "):
                # Tracked entry
                parts = line.split()
                xy = parts[1]
                if xy[0] != '.':
                    staged += 1
                if xy[1] != '.':
                    unstaged += 1
            elif line.startswith("2 "):
                # Renamed / copied
                parts = line.split()
                xy = parts[1]
                if xy[0] != '.':
                    staged += 1
                if xy[1] != '.':
                    unstaged += 1
            elif line.startswith("u "):
                # Unmerged / conflict
                conflicts += 1
            elif line.startswith("? "):
                # Untracked
                untracked += 1

        status.staged = staged
        status.unstaged = unstaged
        status.untracked = untracked
        status.conflicts = conflicts
        status.is_clean = (staged == 0 and unstaged == 0 and untracked == 0 and conflicts == 0)

    except Exception as e:
        status.error = str(e)
        return status

    # 2. Get last commit details
    try:
        res = subprocess.run(
            ["git", "log", "-1", "--format=%h%x09%an%x09%cr%x09%s"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace"
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split("\t")
            if len(parts) >= 1: status.last_commit_hash = parts[0]
            if len(parts) >= 2: status.last_commit_author = parts[1]
            if len(parts) >= 3: status.last_commit_date = parts[2]
            if len(parts) >= 4: status.last_commit_msg = parts[3]
    except Exception:
        pass

    # 3. Get stash count
    try:
        res = subprocess.run(
            ["git", "stash", "list"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace"
        )
        if res.returncode == 0 and res.stdout.strip():
            status.stash_count = len(res.stdout.strip().splitlines())
    except Exception:
        pass

    # 4. Detect GitHub repository from origin remote URL (local-only read)
    try:
        res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=3,
            encoding="utf-8",
            errors="replace"
        )
        if res.returncode == 0 and res.stdout.strip():
            status.github_repo = parse_github_repo(res.stdout.strip())
    except Exception:
        pass

    return status


_GITHUB_URL_PATTERNS = [
    re.compile(r"^https?://(?:[^@/]+@)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^ssh://git@github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
]


def parse_github_repo(remote_url: str) -> Optional[str]:
    """Extract 'owner/repo' from a GitHub remote URL, or return None."""
    url = remote_url.strip()
    for pattern in _GITHUB_URL_PATTERNS:
        m = pattern.match(url)
        if m:
            return f"{m.group(1)}/{m.group(2)}"
    return None


def is_gh_available() -> bool:
    """Return True if GitHub CLI ('gh') is installed in PATH."""
    return shutil.which("gh") is not None


def fetch_github_repo_metadata(
    github_repos: List[str],
    batch_size: int = 20,
    progress_callback=None
) -> Dict[str, Dict[str, Any]]:
    """
    Fetch GitHub repository metadata (open issue count excluding PRs, and isArchived status)
    using 'gh api graphql'. Batches multiple repositories into a single GraphQL request.
    Returns a mapping of 'owner/repo' -> {'open_issues': Optional[int], 'is_archived': Optional[bool]}.
    """
    unique_repos = list(dict.fromkeys(r for r in github_repos if r and "/" in r))
    metadata: Dict[str, Dict[str, Any]] = {}
    if not unique_repos or not is_gh_available():
        return metadata

    total = len(unique_repos)
    completed = 0

    for start in range(0, total, batch_size):
        chunk = unique_repos[start:start + batch_size]
        alias_to_repo: Dict[str, str] = {}
        query_parts = []

        for idx, full_name in enumerate(chunk):
            owner, name = full_name.split("/", 1)
            alias = f"r{idx}"
            alias_to_repo[alias] = full_name
            query_parts.append(
                f"{alias}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                "{ isArchived issues(states: OPEN) { totalCount } }"
            )

        query = "query { " + " ".join(query_parts) + " }"

        try:
            res = subprocess.run(
                ["gh", "api", "graphql", "-f", f"query={query}"],
                capture_output=True,
                text=True,
                timeout=20,
                encoding="utf-8",
                errors="replace"
            )
            # Note: GraphQL may return partial 'data' alongside 'errors' (e.g. if one repo is inaccessible)
            payload = json.loads(res.stdout) if res.stdout.strip() else {}
            data = payload.get("data") or {}
            for alias, full_name in alias_to_repo.items():
                repo_data = data.get(alias)
                if isinstance(repo_data, dict):
                    issues_data = repo_data.get("issues")
                    open_issues = (
                        issues_data["totalCount"]
                        if isinstance(issues_data, dict) and isinstance(issues_data.get("totalCount"), int)
                        else None
                    )
                    is_archived = (
                        repo_data["isArchived"]
                        if isinstance(repo_data.get("isArchived"), bool)
                        else None
                    )
                    metadata[full_name] = {
                        "open_issues": open_issues,
                        "is_archived": is_archived,
                    }
                else:
                    metadata[full_name] = {"open_issues": None, "is_archived": None}
        except Exception:
            for full_name in chunk:
                metadata.setdefault(full_name, {"open_issues": None, "is_archived": None})

        completed += len(chunk)
        if progress_callback:
            progress_callback(completed, total, metadata)

    return metadata


def fetch_github_issue_counts(
    github_repos: List[str],
    batch_size: int = 20,
    progress_callback=None
) -> Dict[str, Optional[int]]:
    """Backwards-compatible helper returning only open issue counts per repo."""
    meta = fetch_github_repo_metadata(github_repos, batch_size=batch_size)
    return {k: v.get("open_issues") for k, v in meta.items()}


def scan_repositories_multithreaded(
    root_dir: str, 
    max_depth: int = 4, 
    exclude_dirs: Optional[Set[str]] = None,
    progress_callback=None,
    max_workers: int = 8
) -> List[RepoStatus]:
    """
    Find and scan all git repos in parallel using ThreadPoolExecutor.
    Optional progress_callback(completed_count, total_count, current_status).
    """
    repo_paths = find_git_repos(root_dir, max_depth=max_depth, exclude_dirs=exclude_dirs)
    total = len(repo_paths)
    results = []

    if total == 0:
        return []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_path = {executor.submit(get_repo_status, path): path for path in repo_paths}
        completed = 0
        for future in as_completed(future_to_path):
            completed += 1
            try:
                repo_status = future.result()
                results.append(repo_status)
                if progress_callback:
                    progress_callback(completed, total, repo_status)
            except Exception as e:
                path = future_to_path[future]
                err_status = RepoStatus(name=os.path.basename(path), path=path, error=str(e))
                results.append(err_status)
                if progress_callback:
                    progress_callback(completed, total, err_status)

    return sorted(results, key=lambda r: r.name.lower())
