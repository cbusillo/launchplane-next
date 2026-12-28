import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from typing import Any, cast

from tests.journey_api import Receipt, oid
from tests.journey_records import registry_package


def wait_for[T](label: str, read: Callable[[], T | None], *, seconds: float = 540) -> T:
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if result := read():
            return result
        sleep(5)
    raise TimeoutError(f"{label} did not finish in {seconds:g} seconds.")


class FixtureGit:
    def __init__(self, github: Path, repo: str, prefix: str, receipt: Receipt) -> None:
        self.github = github
        self.repo = repo
        self.path = f"/repos/{repo}"
        self.prefix = prefix
        self.receipt = receipt
        self.branches: set[str] = set()
        self.changes: set[int] = set()
        self.revisions: set[str] = set()
        canonical = self.read("")
        topics = self.read("topics").get("names", [])
        if (
            not canonical.get("private")
            or canonical.get("default_branch") != "main"
            or "lp-throwaway" not in topics
            or not repo.split("/")[-1].startswith("lp-journey-")
        ):
            raise RuntimeError(f"{repo} is not a private Journey fixture with a protected main.")
        self.id = oid(canonical.get("id"))
        protection = self.read("branches/main/protection")
        checks: dict[str, Any] = protection.get("required_status_checks") or {}
        admins: dict[str, Any] = protection.get("enforce_admins") or {}
        if (
            not admins.get("enabled")
            or protection.get("required_pull_request_reviews") is None
            or not checks.get("strict")
            or "journey-ci" not in (checks.get("contexts") or [])
        ):
            raise RuntimeError("The fixture default branch must require a protected PR and the current Journey check.")
        self.base = self.tip()
        self.tree = self.tree_of(self.base)
        if any(item["path"] not in {".github", "README.md"} for item in self.read("git/trees/" + self.tree)["tree"]):
            raise RuntimeError(f"{repo} has a product tree left from an earlier run. Restore the starting files first.")

    def send(self, path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> object:
        path = self.path + ("/" + path if path else "")
        command = [str(self.github), "api", "--method", method, path]
        if body is not None:
            command += ["--input", "-"]
        result = subprocess.run(  # noqa: S603
            command,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if result.returncode:
            raise RuntimeError(f"GitHub refused {method} {path}: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def api(self, path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> dict[str, Any]:
        value = self.send(path, method=method, body=body)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise RuntimeError(f"GitHub returned an unexpected response for {path}.")
        # noinspection PyUnnecessaryCast
        return cast(dict[str, Any], value)

    def read(self, path: str) -> dict[str, Any]:
        return self.api(path)

    def tip(self) -> str:
        return str(self.read("git/ref/heads/main")["object"]["sha"])

    def tree_of(self, commit: str) -> str:
        return str(self.read(f"git/commits/{commit}")["tree"]["sha"])

    def change(self, label: str, files: dict[str, str], *, restore: bool = False) -> tuple[int, str]:
        parent = self.tip()
        if not restore and parent != self.base:
            raise RuntimeError("The fixture default branch changed before this Journey change.")
        if restore:
            tree = self.tree
        else:
            tree = self.api(
                "git/trees",
                method="POST",
                body={
                    "base_tree": self.tree,
                    "tree": [
                        {"path": path, "mode": "100644", "type": "blob", "content": content} for path, content in files.items()
                    ],
                },
            )["sha"]
        branch = f"{self.prefix}-{label}"
        revision = str(
            self.api("git/commits", method="POST", body={"message": f"Journey {label}", "parents": [parent], "tree": tree})["sha"]
        )
        self.revisions.add(revision)
        self.branches.add(branch)
        self.api("git/refs", method="POST", body={"ref": f"refs/heads/{branch}", "sha": revision})
        pull = self.api(
            "pulls",
            method="POST",
            body={
                "title": f"{self.prefix} {label}",
                "head": branch,
                "base": "main",
                "body": "Disposable fixture for cbusillo/launchplane-next#235.",
            },
        )
        number = oid(pull.get("number"))
        self.changes.add(number)
        self.receipt.record("fixture pull request", {"url": pull["html_url"], "commit": revision})
        return number, revision

    def publication(self, commit: str, event: str) -> int:
        started = monotonic()

        def published() -> int | None:
            runs = self.read(f"actions/workflows/journey-ci.yml/runs?head_sha={commit}&event={event}&per_page=30")["workflow_runs"]
            if len(runs) > 1:
                raise RuntimeError(f"More than one fixture workflow run was found for {commit}.")
            if not runs or runs[0]["status"] != "completed":
                return None
            if runs[0]["conclusion"] != "success":
                raise RuntimeError(f"Fixture publishing failed at {runs[0]['html_url']}.")
            return oid(runs[0]["id"])

        run: int = wait_for("fixture publishing", published)
        self.receipt.record("fixture publishing", {"run": run, "commit": commit, "event": event}, started=started)
        return run

    def confirmed_merge(self, change: int, commit: str) -> None:
        pull = self.read(f"pulls/{change}")
        tip = self.tip()
        if not pull["merged"] or pull["merge_commit_sha"] != tip or pull["head"]["sha"] != commit or pull["base"]["ref"] != "main":
            raise RuntimeError("GitHub did not report the exact fixture change on protected main.")
        self.revisions.add(tip)
        self.receipt.record("verified fixture landing", {"change": change, "head": commit, "default": tip})

    # Puts every open change behind, as someone else's merge would.
    def move_main(self) -> None:
        number, commit = self.change("main-moves", {"journey-main-moved.txt": f"{self.prefix}\n"})
        self.publication(commit, "pull_request")
        self.api(f"pulls/{number}/merge", method="PUT", body={"sha": commit, "merge_method": "merge"})
        self.confirmed_merge(number, commit)

    # Launchplane adds a commit of its own when it brings a change up to date.
    def recognize_updates(self) -> None:
        for number in self.changes:
            head = str(self.read(f"pulls/{number}")["head"]["sha"])
            parents = {str(parent["sha"]) for parent in self.read(f"git/commits/{head}")["parents"]}
            if len(parents) == 2 and parents <= self.revisions:
                self.revisions.add(head)

    # It updates the approved change and merges it by itself, so nothing before this asks it to.
    def await_merge(self, change: int, commit: str) -> str:
        started = monotonic()

        def merged() -> str | None:
            self.recognize_updates()
            pull = self.read(f"pulls/{change}")
            return str(pull["head"]["sha"]) if pull["merged"] else None

        head = wait_for("Launchplane's own update and merge", merged, seconds=1500)
        if head == commit or head not in self.revisions:
            raise RuntimeError("The merged head is not the approved change with only the default branch brought in.")
        self.confirmed_merge(change, head)
        self.receipt.record("updated and merged by Launchplane", {"approved": commit, "landed": head}, started=started)
        return head

    def restore_starting_files(self) -> None:
        self.recognize_updates()
        tip = self.tip()
        if self.tree_of(tip) == self.tree:
            return
        if tip not in self.revisions and not self.owns_merge(tip):
            raise RuntimeError("The fixture default branch gained an unrecognized commit. The branch was left alone.")
        number, commit = self.change("restore", {}, restore=True)
        self.publication(commit, "pull_request")
        if self.tip() != tip:
            raise RuntimeError("The fixture default branch changed while the cleanup PR was checked.")
        self.api(f"pulls/{number}/merge", method="PUT", body={"sha": commit, "merge_method": "merge"})
        self.confirmed_merge(number, commit)
        if self.tree_of(self.tip()) != self.tree:
            raise RuntimeError("The fixture cleanup did not restore the starting tree.")

    def owns_merge(self, tip: str) -> bool:
        for number in self.changes:
            pull = self.read(f"pulls/{number}")
            if pull["merged"] and pull["merge_commit_sha"] == tip and pull["head"]["sha"] in self.revisions:
                self.revisions.add(tip)
                return True
        return False

    def close_traces(self) -> None:
        self.recognize_updates()
        refs = self.send(f"git/matching-refs/heads/{self.prefix}")
        if not isinstance(refs, list):
            raise RuntimeError("GitHub did not list this run's refs.")
        # noinspection PyUnnecessaryCast
        rows = cast(list[dict[str, Any]], refs)
        current = {ref["ref"].removeprefix("refs/heads/"): str(ref["object"]["sha"]) for ref in rows}
        if any(branch not in self.branches or commit not in self.revisions for branch, commit in current.items()):
            raise RuntimeError("A branch with this run's marker no longer matches its recorded commit.")
        for number in sorted(self.changes):
            if self.read(f"pulls/{number}")["state"] == "open":
                self.api(f"pulls/{number}", method="PATCH", body={"state": "closed"})
        for branch in sorted(current):
            self.api(f"git/refs/heads/{branch}", method="DELETE")
        remaining = self.send(f"git/matching-refs/heads/{self.prefix}")
        if remaining or any(self.read(f"pulls/{number}")["state"] != "closed" for number in self.changes):
            raise RuntimeError("The fixture still has this run's open PR or branch.")
        self.receipt.record("fixture refs and PR readback", {"branches": [], "closed": sorted(self.changes)})

    def publishing_runs(self) -> list[int]:
        runs: list[int] = []
        for revision in sorted(self.revisions):
            query = f"actions/workflows/journey-ci.yml/runs?head_sha={revision}&per_page=30"

            def finished(path: str = query) -> dict[str, Any] | None:
                workflow_runs = self.read(path)
                jobs = workflow_runs["workflow_runs"]
                return workflow_runs if jobs and all(run["status"] == "completed" for run in jobs) else None

            found = wait_for("fixture builds before package cleanup", finished)["workflow_runs"]
            runs.extend(oid(run["id"]) for run in found)
        return sorted(set(runs))

    def remove_package(self) -> None:
        workflow = "actions/workflows/journey-cleanup.yml"
        runs = self.publishing_runs()
        if not runs:
            return
        package = registry_package(self.repo)
        if not package:
            raise RuntimeError("The registry reader returned no package to verify after fixture publishing.")
        if (package.get("visibility"), package.get("repository")) != ("private", self.repo):
            raise RuntimeError("The registry reader could not bind the package to this private fixture.")
        previous = {entry["id"] for entry in self.read(f"{workflow}/runs?per_page=30")["workflow_runs"]}
        self.api(
            f"{workflow}/dispatches",
            method="POST",
            body={
                "ref": "main",
                "inputs": {"run_ids": ",".join(map(str, runs)), "package_id": str(oid(package["id"]))},
            },
        )

        def cleaned() -> str | None:
            for run in self.read(f"{workflow}/runs?per_page=30")["workflow_runs"]:
                if run["id"] in previous or run["status"] != "completed":
                    continue
                if run["conclusion"] != "success":
                    raise RuntimeError(f"The fixture package cleanup failed at {run['html_url']}.")
                return str(run["html_url"])
            return None

        result = wait_for("the registry cleanup and readback", cleaned)
        if registry_package(self.repo):
            raise RuntimeError("The registry reader still sees this run's package.")
        self.receipt.record("fixture registry readback", {"repository": self.repo, "cleanup": result, "left": []})
