from __future__ import annotations

import unittest
import importlib
import shutil
import subprocess
import tempfile
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import http.client

from kb_orchestrator.service.git_sync import (
    CODE_REPO_BACKEND,
    CODE_REPO_FRONTEND,
    CODE_REPO_KEYS,
    ERP_PRODUCT_PUSH_BRANCH,
    GIT_PUSH_SYSTEMS,
    LOCAL_SYSTEM_KEY,
    SYSTEM_BRANCH_MAP,
    GitSyncError,
    GitSyncManager,
    GitCommandResult,
    _WorkspaceRecovery,
    _erp_write_guard,
    _recovery_marker_path,
    _run_git,
    _ensure_github_repo_access,
    _format_vs_main,
    _github_api_get,
    _is_sensitive_git_path,
    _vs_main_slot_start,
    _vs_main_snapshot_due,
    git_sync_manager,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


class GitSyncTests(unittest.TestCase):
    def test_push_whitelist(self) -> None:
        self.assertIn(LOCAL_SYSTEM_KEY, GIT_PUSH_SYSTEMS)
        self.assertIn("销售系统", GIT_PUSH_SYSTEMS)
        self.assertIn("产品系统", GIT_PUSH_SYSTEMS)
        self.assertNotIn("客服系统", GIT_PUSH_SYSTEMS)

    def test_system_branch_map_uses_feature_branch(self) -> None:
        for name in GIT_PUSH_SYSTEMS:
            if name == LOCAL_SYSTEM_KEY:
                continue
            self.assertEqual(SYSTEM_BRANCH_MAP[name], ERP_PRODUCT_PUSH_BRANCH)
            self.assertEqual(SYSTEM_BRANCH_MAP[name], "feature-chengkaiwu-xiaoshou")

    @patch("kb_orchestrator.service.git_sync._save_vs_main_snapshot")
    @patch("kb_orchestrator.service.git_sync._load_vs_main_snapshot", return_value={})
    @patch("kb_orchestrator.service.git_sync._fetch_origin_refs", return_value=True)
    @patch("kb_orchestrator.service.git_sync._fetch_origin_ref", return_value=True)
    def test_list_systems_includes_local_and_push_count(
        self, _fetch, _fetch_refs, _load, _save
    ) -> None:
        data = git_sync_manager.list_systems()
        items = data["items"]
        self.assertTrue(any(item["key"] == LOCAL_SYSTEM_KEY for item in items))
        self.assertEqual(sum(1 for item in items if item["can_push"]), len(GIT_PUSH_SYSTEMS))
        self.assertTrue(all(
            item.get("can_merge") is (item["key"] in GIT_PUSH_SYSTEMS and item["key"] != LOCAL_SYSTEM_KEY)
            for item in items
        ))

    @patch("kb_orchestrator.service.git_sync._save_vs_main_snapshot")
    @patch("kb_orchestrator.service.git_sync._load_vs_main_snapshot", return_value={})
    @patch("kb_orchestrator.service.git_sync._fetch_origin_refs", return_value=True)
    @patch("kb_orchestrator.service.git_sync._fetch_origin_ref", return_value=True)
    def test_list_systems_includes_code_repos_pull_only(
        self, _fetch, _fetch_refs, _load, _save
    ) -> None:
        data = git_sync_manager.list_systems()
        items = data["items"]
        keys = [item["key"] for item in items]
        self.assertEqual(keys[:2], [CODE_REPO_BACKEND, CODE_REPO_FRONTEND])
        for item in items:
            if item["key"] not in CODE_REPO_KEYS:
                continue
            self.assertEqual(item["kind"], "code")
            self.assertFalse(item["can_push"])
            self.assertFalse(item["can_merge"])
            self.assertIn("vs_main", item)

    def test_push_forbidden_code_repo(self) -> None:
        with self.assertRaises(GitSyncError) as ctx:
            git_sync_manager.push_git(CODE_REPO_BACKEND)
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_merge_request_forbidden_code_repo(self) -> None:
        with self.assertRaises(GitSyncError) as ctx:
            git_sync_manager.request_merge_main(CODE_REPO_FRONTEND)
        self.assertEqual(ctx.exception.code, "forbidden")

    @patch.object(type(git_sync_manager), "_pull_code", return_value={"ok": True, "action": "pull"})
    def test_pull_latest_routes_code_repo(self, mock_pull) -> None:
        result = git_sync_manager.pull_latest(CODE_REPO_BACKEND)
        mock_pull.assert_called_once()
        self.assertEqual(mock_pull.call_args.args[0], CODE_REPO_BACKEND)
        self.assertTrue(result["ok"])

    def test_run_git_network_command_times_out(self) -> None:
        with patch(
            "kb_orchestrator.service.git_sync.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=60),
        ):
            with self.assertRaises(GitSyncError) as caught:
                _run_git(["fetch", "origin", "main"], Path("."), check=False)
        self.assertEqual(caught.exception.code, "timeout")

    def test_run_git_local_command_has_no_timeout(self) -> None:
        with patch("kb_orchestrator.service.git_sync.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                args=["git"], returncode=0, stdout="true\\n", stderr=""
            )
            result = _run_git(["rev-parse", "--is-inside-work-tree"], Path("."))
        self.assertIsNone(run.call_args.kwargs["timeout"])
        self.assertTrue(result.ok)

    @patch("kb_orchestrator.service.git_sync._save_vs_main_snapshot")
    @patch("kb_orchestrator.service.git_sync._load_vs_main_snapshot", return_value={})
    @patch("kb_orchestrator.service.git_sync._fetch_origin_refs", return_value=True)
    @patch("kb_orchestrator.service.git_sync._fetch_origin_ref", return_value=True)
    def test_list_systems_includes_vs_main(self, _fetch, _fetch_refs, _load, _save) -> None:
        data = git_sync_manager.list_systems()
        erp_pairs = []
        for item in data["items"]:
            self.assertIn("vs_main", item)
            vs_main = item["vs_main"]
            self.assertIn("ahead", vs_main)
            self.assertIn("behind", vs_main)
            self.assertIn("label", vs_main)
            self.assertIn("hint", vs_main)
            self.assertIn("state", vs_main)
            if item.get("kind") == "erp":
                erp_pairs.append((vs_main.get("ahead"), vs_main.get("behind")))
                self.assertIn("compared_at", vs_main)
        self.assertTrue(erp_pairs)
        self.assertEqual(len(set(erp_pairs)), 1)

    def test_format_vs_main_labels(self) -> None:
        synced = _format_vs_main(0, 0, fetched=True, can_merge=True)
        self.assertEqual(synced["state"], "synced")
        self.assertEqual(synced["label"], "已同步")
        self.assertEqual(synced["hint"], "synced")

        behind = _format_vs_main(0, 3, fetched=True, can_merge=True)
        self.assertEqual(behind["state"], "behind")
        self.assertEqual(behind["label"], "落后 3 · 建议拉取")
        self.assertEqual(behind["hint"], "pull")

        ahead_merge = _format_vs_main(2, 0, fetched=True, can_merge=True)
        self.assertEqual(ahead_merge["label"], "超前 2 · 可合并")
        self.assertEqual(ahead_merge["hint"], "merge")

        ahead_push = _format_vs_main(2, 0, fetched=True, can_merge=False, can_push=True)
        self.assertEqual(ahead_push["label"], "超前 2 · 可推送")
        self.assertEqual(ahead_push["hint"], "push")

        ahead_readonly = _format_vs_main(2, 0, fetched=True, can_merge=False, can_push=False)
        self.assertEqual(ahead_readonly["label"], "超前 2")
        self.assertEqual(ahead_readonly["hint"], "synced")

        diverged = _format_vs_main(2, 3, fetched=True, can_merge=True)
        self.assertEqual(diverged["state"], "diverged")
        self.assertEqual(diverged["label"], "分叉：超前 2 · 落后 3 · 先拉取")
        self.assertEqual(diverged["hint"], "pull")

        unknown = _format_vs_main(None, None, fetched=False, can_merge=True)
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(unknown["label"], "无法比较")

    def test_push_forbidden_system(self) -> None:
        with self.assertRaises(GitSyncError) as ctx:
            git_sync_manager.push_git("客服系统")
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_merge_request_forbidden_system(self) -> None:
        with self.assertRaises(GitSyncError) as ctx:
            git_sync_manager.request_merge_main("客服系统")
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_merge_request_forbidden_local(self) -> None:
        with self.assertRaises(GitSyncError) as ctx:
            git_sync_manager.request_merge_main(LOCAL_SYSTEM_KEY)
        self.assertEqual(ctx.exception.code, "forbidden")

    @patch("kb_orchestrator.service.git_sync._erp_write_guard", side_effect=lambda repo: nullcontext())
    @patch("kb_orchestrator.service.git_sync._preflight_erp_push", return_value=False)
    @patch.object(type(git_sync_manager), "_merge_feature_into_main")
    @patch.object(type(git_sync_manager), "_push_erp_system")
    def test_merge_request_pushes_then_merges(self, mock_push, mock_merge, _preflight, _guard) -> None:
        mock_push.return_value = {
            "ok": True,
            "skipped": False,
            "message": "销售系统：已推送到 feature-chengkaiwu-xiaoshou",
            "logs": ["pushed"],
        }
        mock_merge.return_value = {
            "ok": True,
            "action": "merge-request",
            "system": "销售系统",
            "message": "销售系统：已将 feature-chengkaiwu-xiaoshou 合并到 main 并推送",
            "logs": ["merged"],
        }
        result = git_sync_manager.request_merge_main("销售系统")
        mock_push.assert_called_once()
        mock_merge.assert_called_once()
        self.assertEqual(mock_push.call_args.args[0], "销售系统")
        self.assertEqual(mock_merge.call_args.args[0], "销售系统")
        self.assertFalse(result["skipped"])
        self.assertIn("已推送到", result["message"])
        self.assertIn("合并到 main", result["message"])
        self.assertTrue(any("① 推送到" in line for line in result["logs"]))
        self.assertTrue(any("② 合并" in line for line in result["logs"]))

    @patch("kb_orchestrator.service.git_sync._erp_write_guard", side_effect=lambda repo: nullcontext())
    @patch("kb_orchestrator.service.git_sync._preflight_erp_push", return_value=False)
    @patch.object(type(git_sync_manager), "_merge_feature_into_main")
    @patch.object(type(git_sync_manager), "_push_erp_system")
    def test_merge_request_push_skipped_still_merges(self, mock_push, mock_merge, _preflight, _guard) -> None:
        mock_push.return_value = {
            "ok": True,
            "skipped": True,
            "message": "销售系统：无变更，无需推送",
            "logs": [],
        }
        mock_merge.return_value = {
            "ok": True,
            "action": "merge-request",
            "skipped": True,
            "message": "销售系统：feature-chengkaiwu-xiaoshou 没有领先 main 的提交，无需合并",
            "logs": ["no-op"],
        }
        result = git_sync_manager.request_merge_main("销售系统")
        mock_merge.assert_called_once()
        self.assertTrue(result["push_skipped"])
        self.assertTrue(result["skipped"])
        self.assertIn("无新变更", result["message"])

    @patch("kb_orchestrator.service.git_sync._erp_write_guard", side_effect=lambda repo: nullcontext())
    @patch("kb_orchestrator.service.git_sync._preflight_erp_push", return_value=False)
    @patch.object(type(git_sync_manager), "_merge_feature_into_main")
    @patch.object(type(git_sync_manager), "_push_erp_system")
    def test_merge_request_push_failure_skips_merge(self, mock_push, mock_merge, _preflight, _guard) -> None:
        mock_push.side_effect = GitSyncError("push failed")
        with self.assertRaises(GitSyncError):
            git_sync_manager.request_merge_main("销售系统")
        mock_merge.assert_not_called()

    @patch("kb_orchestrator.service.git_sync._github_request")
    def test_ensure_github_repo_access_translates_404(self, mock_req) -> None:
        def side_effect(method, url, token, payload=None, **kwargs):
            if url.endswith("/user"):
                return {"login": "chengkaiwu-govee"}
            raise GitSyncError(
                "GitHub API 请求失败（404）",
                details="Not Found",
                code="github_api",
            )

        mock_req.side_effect = side_effect
        with self.assertRaises(GitSyncError) as ctx:
            _ensure_github_repo_access("igovee", "ERP_product", "token")
        self.assertEqual(ctx.exception.code, "github_repo_forbidden")
        self.assertIn("igovee/ERP_product", str(ctx.exception))
        self.assertIn("chengkaiwu-govee", ctx.exception.details)

    def test_sensitive_git_path_rules(self) -> None:
        self.assertTrue(_is_sensitive_git_path("config/daily-kb-sync.env"))
        self.assertTrue(_is_sensitive_git_path(".env"))
        self.assertFalse(_is_sensitive_git_path("config/daily-kb-sync.env.example"))
        self.assertFalse(_is_sensitive_git_path("方案设计/foo.html"))


class GitWorktreeSafetyTests(unittest.TestCase):
    """所有写操作均在临时真实仓库；绝不使用默认 ERP 路径。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="kb-sync-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "本地" / "prompt-lib").mkdir(parents=True)
        self.repo = self.root / "ERP_product"
        self.remote = self.root / "origin.git"
        self.repo.mkdir()
        self.git("init", "--bare", str(self.remote), cwd=self.root)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Git Safety Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.quotepath", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        self.write("销售系统/base.md", "base\n")
        self.write("其他系统/base.md", "other\n")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-u", "origin", "main")
        self.git("checkout", "-b", ERP_PRODUCT_PUSH_BRANCH)
        self.git("push", "-u", "origin", ERP_PRODUCT_PUSH_BRANCH)
        self.manager = GitSyncManager()

    def git(self, *args, cwd=None) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True, text=True)
        if proc.returncode:
            self.fail(f"git {args}: {proc.stdout}\n{proc.stderr}")
        return proc.stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def feature_commit(self) -> None:
        self.write("销售系统/feature.md", "feature\n")
        self.git("add", ".")
        self.git("commit", "-m", "feature")
        self.git("push", "origin", ERP_PRODUCT_PUSH_BRANCH)

    def state(self) -> tuple[str, ...]:
        return (self.git("rev-parse", "HEAD"), self.git("branch", "--show-current"),
                self.git("status", "--porcelain", "-z"), self.git("stash", "list"),
                self.git("ls-remote", "origin"))

    def assert_no_mutations(self, commands) -> None:
        self.assertFalse([c for c in commands if c[0] in {"stash", "commit", "push", "clean", "checkout"}], commands)

    def test_main_worktree_occupied_prevents_first_push_without_side_effects(self) -> None:
        occupied = self.root / "main worktree\n含空格"
        self.git("worktree", "add", str(occupied), "main")
        self.write("销售系统/saved.md", "saved\n")
        before = self.state()
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertEqual(ctx.exception.code, "worktree_in_use")
        self.assertEqual(Path(ctx.exception.result["worktree_path"]), occupied.resolve())
        self.assertEqual(self.state(), before)
        self.assert_no_mutations([c.args[0] for c in commands.call_args_list])

    def test_feature_occupied_prevents_push_without_side_effects(self) -> None:
        self.git("checkout", "main")
        occupied = self.root / "feature worktree"
        self.git("worktree", "add", str(occupied), ERP_PRODUCT_PUSH_BRANCH)
        self.write("销售系统/saved.md", "saved\n")
        before = self.state()
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.push_git("销售系统", erp_root=self.root)
        self.assertEqual(ctx.exception.code, "worktree_in_use")
        self.assertEqual(self.state(), before)
        self.assert_no_mutations([c.args[0] for c in commands.call_args_list])

    def test_noop_on_main_does_not_require_feature_or_main(self) -> None:
        self.git("checkout", "--detach")
        self.git("worktree", "add", str(self.root / "main"), "main")
        self.git("worktree", "add", str(self.root / "feature"), ERP_PRODUCT_PUSH_BRANCH)
        self.write("其他系统/local.md", "untouched\n")
        before = self.state()
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertTrue(result["skipped"])
        self.assertEqual(self.state(), before)
        self.assert_no_mutations([c.args[0] for c in commands.call_args_list])
        self.git("worktree", "remove", str(self.root / "main"))
        self.git("checkout", "main")
        result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertTrue(result["skipped"])

    def test_dirty_old_branch_is_rejected_and_clean_old_branch_can_merge(self) -> None:
        self.feature_commit()
        self.git("checkout", "main")
        self.write("销售系统/saved.md", "saved\n")
        before = self.state()
        with self.assertRaises(GitSyncError) as ctx:
            self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertEqual(ctx.exception.code, "wrong_branch")
        self.assertIn(ERP_PRODUCT_PUSH_BRANCH, str(ctx.exception))
        self.assertEqual(self.state(), before)
        (self.repo / "销售系统/saved.md").unlink()
        result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertTrue(result["push_skipped"])
        self.assertTrue(result["merge_ok"])
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))

    def test_feature_repeated_push_keeps_saved_files_and_other_index(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        self.write("其他系统/staged.md", "staged\n")
        self.git("add", "其他系统/staged.md")
        self.write("其他系统/loose.md", "loose\n")
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            first = self.manager.push_git("销售系统", erp_root=self.root)
            second = self.manager.push_git("销售系统", erp_root=self.root)
        self.assertTrue(first["pushed"])
        self.assertTrue(second["skipped"])
        self.assertEqual((self.repo / "销售系统/saved.md").read_text(), "saved\n")
        self.assertEqual(self.git("show", f"origin/{ERP_PRODUCT_PUSH_BRANCH}:销售系统/saved.md"), "saved")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "其他系统/staged.md")
        self.assertFalse(self.git("ls-tree", "--name-only", "HEAD", "其他系统/staged.md"))
        self.assertFalse(any(c.args[0][0] == "clean" for c in commands.call_args_list))

    def test_push_preserves_other_system_tracked_unstaged_bytes(self) -> None:
        self.write("销售系统/base.md", "target tracked edit\n")
        other = self.repo / "其他系统/base.md"
        original = b"other local edit\r\n\xe4\xb8\xad\xe6\x96\x87\n\x00end\n"
        other.write_bytes(original)
        before_diff = self.git("diff", "--binary", "--", "其他系统/")
        result = self.manager.push_git("销售系统", erp_root=self.root)
        self.assertTrue(result["pushed"])
        self.assertEqual(other.read_bytes(), original)
        self.assertEqual(self.git("diff", "--binary", "--", "其他系统/"), before_diff)
        self.assertEqual(self.git("diff", "--cached", "--name-only", "--", "其他系统/"), "")
        self.assertEqual(self.git("show", "HEAD:其他系统/base.md"), "other")

    def test_push_then_merge_preserves_other_system_tracked_unstaged_bytes(self) -> None:
        self.write("销售系统/base.md", "target tracked edit\n")
        other = self.repo / "其他系统/base.md"
        original = "other local edit\r\n中文\nend\n".encode("utf-8")
        other.write_bytes(original)
        before_diff = self.git("diff", "--binary", "--", "其他系统/")
        result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertTrue(result["merge_ok"])
        self.assertEqual(other.read_bytes(), original)
        self.assertEqual(self.git("diff", "--binary", "--", "其他系统/"), before_diff)
        self.assertEqual(self.git("diff", "--cached", "--name-only", "--", "其他系统/"), "")
        self.assertEqual(self.git("show", "HEAD:其他系统/base.md"), "other")
        self.assertEqual(self.git("show", "origin/main:其他系统/base.md"), "other")

    def remote_update(self, rel: str, text: str, branch: str = ERP_PRODUCT_PUSH_BRANCH) -> None:
        peer = self.root / "peer"
        self.git("clone", str(self.remote), str(peer), cwd=self.root)
        self.git("config", "user.name", "Remote Test", cwd=peer)
        self.git("config", "user.email", "remote@example.invalid", cwd=peer)
        self.git("config", "commit.gpgsign", "false", cwd=peer)
        self.git("checkout", branch, cwd=peer)
        path = peer / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.git("add", ".", cwd=peer)
        self.git("commit", "-m", "remote update", cwd=peer)
        self.git("push", "origin", branch, cwd=peer)

    def test_remote_same_system_new_file_survives_local_delta(self) -> None:
        self.write("销售系统/local.md", "local\n")
        self.remote_update("销售系统/remote.md", "new remote\n")
        result = self.manager.push_git("销售系统", erp_root=self.root)
        self.assertTrue(result["pushed"])
        for rel, value in (("local.md", "local"), ("remote.md", "new remote")):
            self.assertEqual(self.git("show", f"origin/{ERP_PRODUCT_PUSH_BRANCH}:销售系统/{rel}"), value)
            self.assertEqual((self.repo / "销售系统" / rel).read_text().strip(), value)

    def test_remote_main_new_file_survives_local_delta(self) -> None:
        self.write("销售系统/local.md", "local\n")
        self.remote_update("销售系统/from-main.md", "main update\n", branch="main")
        self.manager.push_git("销售系统", erp_root=self.root)
        self.assertEqual(self.git("show", f"origin/{ERP_PRODUCT_PUSH_BRANCH}:销售系统/from-main.md"), "main update")

    def test_same_file_remote_conflict_retains_backup_and_stash_without_push(self) -> None:
        self.write("销售系统/base.md", "local replacement\n")
        self.remote_update("销售系统/base.md", "remote replacement\n")
        remote_before = self.git("ls-remote", "origin")
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.push_git("销售系统", erp_root=self.root)
        error = ctx.exception
        backup = Path(error.result["backup_path"])
        self.addCleanup(shutil.rmtree, backup, True)
        self.assertTrue(backup.is_dir())
        self.assertEqual((backup / "销售系统/base.md").read_text(), "local replacement\n")
        self.assertTrue(error.result["stash_oid"])
        self.assertEqual(self.git("ls-remote", "origin"), remote_before)
        self.assertFalse(any(c.args[0][0] in {"push", "clean"} for c in commands.call_args_list))

    def test_restore_checks_branch_and_sha_before_applying_and_keeps_backup(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        recovery = _WorkspaceRecovery(self.repo, "销售系统")
        recovery.save()
        self.addCleanup(shutil.rmtree, recovery.backup_dir, True)
        self.git("checkout", "main")
        def fail_checkout(args, cwd, **kwargs):
            if args == ["checkout", ERP_PRODUCT_PUSH_BRANCH]:
                return GitCommandResult(1, "", "simulated checkout failure")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_checkout) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                recovery.restore(recovery.sha)
        recovery.finish()
        self.assertEqual(ctx.exception.code, "restore_failed")
        self.assertTrue(recovery.backup_dir.is_dir())
        self.assertIn(str(recovery.backup_dir), ctx.exception.details)
        self.assertFalse(any(c.args[0][:2] == ["stash", "apply"] for c in commands.call_args_list))
        self.assertFalse(recovery.restored)

    def test_restore_rejects_wrong_sha_even_on_original_branch(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        recovery = _WorkspaceRecovery(self.repo, "销售系统")
        recovery.save()
        self.addCleanup(shutil.rmtree, recovery.backup_dir, True)
        self.git("commit", "--allow-empty", "-m", "external move")
        with self.assertRaises(GitSyncError):
            recovery.restore(recovery.sha)
        self.assertTrue(recovery.backup_dir.is_dir())
        self.assertFalse((self.repo / "销售系统/saved.md").exists())

    def test_restore_applies_original_oid_with_index_not_latest_shared_stash(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        self.git("add", "销售系统/saved.md")
        recovery = _WorkspaceRecovery(self.repo, "销售系统")
        recovery.save()
        self.addCleanup(shutil.rmtree, recovery.backup_dir, True)
        linked = self.root / "other worktree"
        self.git("worktree", "add", "-b", "other", str(linked))
        (linked / "unrelated.md").write_text("unrelated\n")
        self.git("stash", "push", "-u", "-m", "other worktree stash", cwd=linked)
        latest = self.git("rev-parse", "refs/stash")
        self.assertNotEqual(latest, recovery.stash_oid)
        with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
            recovery.restore(recovery.sha)
        self.assertIn(["stash", "apply", "--index", recovery.stash_oid], [c.args[0] for c in commands.call_args_list])
        self.assertEqual(self.git("rev-parse", "refs/stash"), latest)
        self.assertTrue((self.repo / "销售系统/saved.md").is_file())
        self.assertFalse((self.repo / "unrelated.md").exists())
        self.assertIn("saved.md", self.git("diff", "--cached", "--name-only"))
        recovery.finish()
        self.assertFalse(recovery.backup_dir.exists())

    def test_merge_restore_failure_keeps_backup_and_reports_main_already_pushed(self) -> None:
        self.feature_commit()
        self.write("其他系统/untracked.md", "keep me\n")
        def fail_restore(args, cwd, **kwargs):
            if args == ["checkout", ERP_PRODUCT_PUSH_BRANCH]:
                return GitCommandResult(1, "", "cannot restore")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_restore) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.request_merge_main("销售系统", erp_root=self.root)
        error = ctx.exception
        backup = Path(error.result["backup_path"])
        self.addCleanup(shutil.rmtree, backup, True)
        self.assertTrue(backup.is_dir())
        self.assertTrue(error.result["stash_oid"])
        self.assertTrue(error.result["main_pushed"])
        self.assertTrue(error.result["push_ok"])
        self.assertFalse(error.result["merge_ok"])
        self.assertFalse(any(c.args[0][:2] == ["stash", "apply"] for c in commands.call_args_list))
        self.assertFalse(any(c.args[0][0] == "clean" for c in commands.call_args_list))
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "origin/main"), self.git("rev-parse", f"origin/{ERP_PRODUCT_PUSH_BRANCH}"))

    def test_merge_rechecks_main_immediately_before_checkout(self) -> None:
        self.feature_commit()
        self.write("其他系统/local.md", "keep\n")
        occupied = self.root / "racing worktree"
        real_save = _WorkspaceRecovery.save
        def occupy_after_stash(recovery):
            real_save(recovery)
            self.git("worktree", "add", str(occupied), "main")
        with patch.object(_WorkspaceRecovery, "save", occupy_after_stash):
            with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
                with self.assertRaises(GitSyncError) as ctx:
                    self.manager.request_merge_main("销售系统", erp_root=self.root)
        error = ctx.exception
        self.assertEqual(error.code, "worktree_in_use")
        self.addCleanup(shutil.rmtree, error.result["backup_path"], True)
        self.assertEqual((self.repo / "其他系统/local.md").read_text(), "keep\n")
        self.assertFalse(any(c.args[0] == ["checkout", "main"] for c in commands.call_args_list))
        self.assertFalse(any(c.args[0][0] in {"push", "clean"} for c in commands.call_args_list))

    def test_detached_original_restores_exact_sha_and_index(self) -> None:
        self.feature_commit()
        self.git("checkout", "--detach", "main")
        sha = self.git("rev-parse", "HEAD")
        self.write("其他系统/staged.md", "keep staged\n")
        self.git("add", "其他系统/staged.md")
        result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertTrue(result["merge_ok"])
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), sha)
        self.assertIn("staged.md", self.git("diff", "--cached", "--name-only"))

    def test_failed_push_retry_reports_unpushed_commits_instead_of_noop(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        def fail_push(args, cwd, **kwargs):
            if args == ["push", "origin", ERP_PRODUCT_PUSH_BRANCH]:
                return GitCommandResult(1, "", "simulated push rejection")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_push):
            with self.assertRaises(GitSyncError) as first:
                self.manager.push_git("销售系统", erp_root=self.root)
        self.addCleanup(shutil.rmtree, first.exception.result["backup_path"], True)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", f"origin/{ERP_PRODUCT_PUSH_BRANCH}"))
        before = self.state()
        for action in (self.manager.push_git, self.manager.request_merge_main):
            with self.subTest(action=action.__name__):
                with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
                    with self.assertRaises(GitSyncError) as retry:
                        action("销售系统", erp_root=self.root)
                self.assertEqual(retry.exception.code, "unpushed_commits")
                self.assertIn("git push origin", str(retry.exception))
                self.assertEqual(self.state(), before)
                self.assert_no_mutations([c.args[0] for c in commands.call_args_list])

    def test_common_dir_lock_blocks_second_manager_and_linked_worktree(self) -> None:
        linked = self.root / "linked-workspace" / "ERP_product"
        linked.parent.mkdir()
        (linked.parent / "本地/prompt-lib").mkdir(parents=True)
        self.git("worktree", "add", "-b", "linked", str(linked))
        other = GitSyncManager()
        with _erp_write_guard(self.repo):
            for root in (self.root, linked.parent):
                for name in ("push_git", "request_merge_main", "pull_latest"):
                    with self.subTest(root=root, action=name):
                        with self.assertRaises(GitSyncError) as ctx:
                            getattr(other, name)("销售系统", erp_root=root)
                        self.assertEqual(ctx.exception.code, "busy")
                        self.assertFalse(other.status_snapshot()["busy"])
        self.assertTrue(other.push_git("销售系统", erp_root=self.root)["skipped"])

    def test_common_dir_lock_blocks_child_process_and_unlocks_afterward(self) -> None:
        script = """
import sys
from pathlib import Path
from kb_orchestrator.service.git_sync import GitSyncManager, GitSyncError
try:
    GitSyncManager().push_git('销售系统', erp_root=Path(sys.argv[1]))
except GitSyncError as exc:
    print(exc.code)
else:
    print('unlocked')
"""
        with _erp_write_guard(self.repo):
            child = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, text=True)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout.strip(), "busy")
        child = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, text=True)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout.strip(), "unlocked")

    def test_common_dir_lock_spans_both_merge_stages(self) -> None:
        other = GitSyncManager()
        checks = []
        def assert_blocked(*args):
            with self.assertRaises(GitSyncError) as ctx:
                other.push_git("销售系统", erp_root=self.root)
            checks.append(ctx.exception.code)
            return {"ok": True, "skipped": True, "logs": []}
        with patch.object(self.manager, "_push_erp_system", side_effect=assert_blocked):
            with patch.object(self.manager, "_merge_feature_into_main", side_effect=assert_blocked):
                result = self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.assertEqual(checks, ["busy", "busy"])
        self.assertTrue(result["merge_ok"])

    def test_restore_failure_marker_blocks_every_next_erp_entry(self) -> None:
        self.feature_commit()
        self.write("其他系统/base.md", "local tracked edit\n")
        def fail_restore(args, cwd, **kwargs):
            if args == ["checkout", ERP_PRODUCT_PUSH_BRANCH]:
                return GitCommandResult(1, "", "cannot restore")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_restore):
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.request_merge_main("销售系统", erp_root=self.root)
        self.addCleanup(shutil.rmtree, ctx.exception.result["backup_path"], True)
        marker = _recovery_marker_path(self.repo)
        self.assertTrue(marker.is_file())
        self.assertIn(ctx.exception.result["stash_oid"], marker.read_text())
        before = self.state()
        for name in ("push_git", "request_merge_main", "pull_latest"):
            with self.subTest(action=name):
                with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
                    with self.assertRaises(GitSyncError) as blocked:
                        getattr(GitSyncManager(), name)("销售系统", erp_root=self.root)
                self.assertEqual(blocked.exception.code, "recovery_required")
                self.assertEqual(blocked.exception.result["recovery_marker"], str(marker))
                self.assertEqual(self.state(), before)
                self.assert_no_mutations([c.args[0] for c in commands.call_args_list])

    def test_successful_recovery_after_business_error_clears_marker(self) -> None:
        self.write("销售系统/base.md", "local tracked edit\n")
        def fail_pull(args, cwd, **kwargs):
            if args[0] == "pull":
                return GitCommandResult(1, "", "network unavailable")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_pull):
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.push_git("销售系统", erp_root=self.root)
        self.addCleanup(shutil.rmtree, ctx.exception.result["backup_path"], True)
        self.assertFalse(_recovery_marker_path(self.repo).exists())
        self.assertEqual((self.repo / "销售系统/base.md").read_text(), "local tracked edit\n")
        self.assertTrue(self.manager.push_git("销售系统", erp_root=self.root)["pushed"])
        self.assertFalse(_recovery_marker_path(self.repo).exists())

    def test_pull_restore_failure_marks_recovery_and_success_clears_it(self) -> None:
        self.write("其他系统/base.md", "local tracked edit\n")
        self.assertTrue(self.manager.pull_latest("销售系统", erp_root=self.root)["ok"])
        self.assertFalse(_recovery_marker_path(self.repo).exists())
        self.assertEqual((self.repo / "其他系统/base.md").read_text(), "local tracked edit\n")
        def fail_apply(args, cwd, **kwargs):
            if args[:2] == ["stash", "apply"]:
                return GitCommandResult(1, "", "simulated restore failure")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_apply):
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.pull_latest("销售系统", erp_root=self.root)
        self.addCleanup(shutil.rmtree, ctx.exception.result["backup_path"], True)
        self.assertEqual(ctx.exception.code, "restore_failed")
        self.assertTrue(_recovery_marker_path(self.repo).exists())
        with self.assertRaises(GitSyncError) as retry:
            self.manager.pull_latest("销售系统", erp_root=self.root)
        self.assertEqual(retry.exception.code, "recovery_required")

    def test_stash_failure_stops_before_pull_checkout_or_push(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        before = self.state()
        def fail_stash(args, cwd, **kwargs):
            if args[:2] == ["stash", "push"]:
                return GitCommandResult(1, "", "stash failed")
            return _run_git(args, cwd, **kwargs)
        with patch("kb_orchestrator.service.git_sync._run_git", side_effect=fail_stash) as commands:
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.push_git("销售系统", erp_root=self.root)
        self.addCleanup(shutil.rmtree, ctx.exception.result["backup_path"], True)
        self.assertEqual(self.state(), before)
        self.assertFalse([c for c in commands.call_args_list if c.args[0][0] in {"pull", "merge", "checkout", "push", "clean"}])

    def test_unfinished_merge_and_rebase_are_not_aborted_or_stashed(self) -> None:
        git_dir = Path(self.git("rev-parse", "--absolute-git-dir"))
        for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply"):
            with self.subTest(marker=marker):
                path = git_dir / marker
                if marker == "MERGE_HEAD":
                    path.write_text(self.git("rev-parse", "HEAD") + "\n")
                else:
                    path.mkdir()
                with patch("kb_orchestrator.service.git_sync._run_git", wraps=_run_git) as commands:
                    with self.assertRaises(GitSyncError) as ctx:
                        self.manager.request_merge_main("销售系统", erp_root=self.root)
                self.assertEqual(ctx.exception.code, "operation_in_progress")
                self.assertTrue(path.exists())
                self.assert_no_mutations([c.args[0] for c in commands.call_args_list])
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()

    def test_second_stage_failure_preserves_first_stage_result_in_api(self) -> None:
        self.write("销售系统/saved.md", "saved\n")
        app_module = importlib.import_module("kb_orchestrator.service.app")
        failure = GitSyncError("main rejected", code="worktree_in_use", details="/other/main")
        with patch.object(self.manager, "_merge_feature_into_main", side_effect=failure):
            with self.assertRaises(GitSyncError) as ctx:
                self.manager.request_merge_main("销售系统", erp_root=self.root)
        error = ctx.exception
        self.assertTrue(error.result["push_ok"])
        self.assertFalse(error.result["push_skipped"])
        self.assertFalse(error.result["merge_ok"])
        self.assertTrue(error.result["stages"]["push"]["ok"])
        self.assertTrue((self.repo / "销售系统/saved.md").exists())
        with patch.object(app_module.git_sync_manager, "request_merge_main", side_effect=error):
            with self.assertRaises(app_module.HTTPException) as api_error:
                app_module.api_git_merge_request("销售系统")
        self.assertEqual(api_error.exception.status_code, 409)
        self.assertTrue(api_error.exception.detail["push_ok"])
        self.assertIn("stages", api_error.exception.detail)


class VsMainSnapshotTests(unittest.TestCase):
    def test_due_when_missing(self) -> None:
        now = datetime(2026, 9, 21, 15, 0, tzinfo=SHANGHAI)
        self.assertTrue(_vs_main_snapshot_due(None, now))

    def test_not_due_after_today_slot(self) -> None:
        now = datetime(2026, 9, 21, 15, 0, tzinfo=SHANGHAI)
        compared = datetime(2026, 9, 21, 10, 2, tzinfo=SHANGHAI)
        self.assertFalse(_vs_main_snapshot_due(compared, now))

    def test_due_when_compared_before_today_slot(self) -> None:
        now = datetime(2026, 9, 21, 15, 0, tzinfo=SHANGHAI)
        compared = datetime(2026, 9, 21, 9, 0, tzinfo=SHANGHAI)
        self.assertTrue(_vs_main_snapshot_due(compared, now))

    def test_not_due_before_10_if_yesterday_after_slot(self) -> None:
        now = datetime(2026, 9, 21, 9, 0, tzinfo=SHANGHAI)
        compared = datetime(2026, 9, 20, 10, 5, tzinfo=SHANGHAI)
        self.assertFalse(_vs_main_snapshot_due(compared, now))
        self.assertEqual(
            _vs_main_slot_start(now),
            datetime(2026, 9, 20, 10, 0, tzinfo=SHANGHAI),
        )

    def test_due_at_exactly_10_with_yesterday_snapshot(self) -> None:
        now = datetime(2026, 9, 21, 10, 0, tzinfo=SHANGHAI)
        compared = datetime(2026, 9, 20, 10, 5, tzinfo=SHANGHAI)
        self.assertTrue(_vs_main_snapshot_due(compared, now))

    @patch("kb_orchestrator.service.git_sync._save_vs_main_snapshot")
    @patch("kb_orchestrator.service.git_sync._fetch_origin_refs")
    @patch("kb_orchestrator.service.git_sync._fetch_origin_ref")
    def test_list_systems_uses_cached_vs_main(
        self, mock_fetch_ref, mock_fetch_refs, _save
    ) -> None:
        compared = _vs_main_slot_start() + timedelta(minutes=5)
        snapshot = {
            "compared_at": compared.isoformat(),
            "product": {"ahead": 2, "behind": 9, "fetched": True},
            "local": {"ahead": 0, "behind": 0, "fetched": True},
        }
        with patch(
            "kb_orchestrator.service.git_sync._load_vs_main_snapshot",
            return_value=snapshot,
        ):
            data = git_sync_manager.list_systems()
        mock_fetch_refs.assert_not_called()
        mock_fetch_ref.assert_not_called()
        erp = next(item for item in data["items"] if item.get("kind") == "erp")
        self.assertEqual(erp["vs_main"]["ahead"], 2)
        self.assertEqual(erp["vs_main"]["behind"], 9)
        self.assertEqual(erp["vs_main"]["label"], "分叉：超前 2 · 落后 9 · 先拉取")
        self.assertEqual(erp["vs_main"]["compared_at"], compared.isoformat())
        local = next(item for item in data["items"] if item["key"] == LOCAL_SYSTEM_KEY)
        self.assertEqual(local["vs_main"]["ahead"], 0)
        self.assertEqual(local["vs_main"]["behind"], 0)
        self.assertEqual(data["vs_main_compared_at"], compared.isoformat())


def _response(payload: bytes):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return payload

    return Response()


def _incomplete_read():
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise http.client.IncompleteRead(b'{"workflow_runs":', 20)

    return Response()


class GithubApiRetryTests(unittest.TestCase):
    @patch("kb_orchestrator.service.git_sync.time.sleep")
    @patch("kb_orchestrator.service.git_sync.urllib.request.urlopen")
    def test_github_api_get_retries_incomplete_read(self, urlopen, _sleep) -> None:
        urlopen.side_effect = [
            _incomplete_read(),
            _response(b'{"workflow_runs": []}'),
        ]
        result = _github_api_get("repos/o/n/actions/runs")
        self.assertEqual(result, {"workflow_runs": []})
        self.assertEqual(urlopen.call_count, 2)

    @patch("kb_orchestrator.service.git_sync.time.sleep")
    @patch("kb_orchestrator.service.git_sync.urllib.request.urlopen")
    def test_github_api_get_incomplete_read_becomes_git_sync_error(self, urlopen, _sleep) -> None:
        urlopen.side_effect = [_incomplete_read(), _incomplete_read(), _incomplete_read()]
        with self.assertRaises(GitSyncError) as ctx:
            _github_api_get("repos/o/n/actions/runs")
        self.assertEqual(ctx.exception.code, "github_api")
        self.assertIn("IncompleteRead", ctx.exception.details)
        self.assertEqual(urlopen.call_count, 3)

    @patch("kb_orchestrator.service.git_sync.time.sleep")
    @patch("kb_orchestrator.service.git_sync._github_api_get")
    @patch("kb_orchestrator.service.git_sync._live_stamp_matches", return_value=(False, "sha=old"))
    @patch("kb_orchestrator.service.git_sync._load_github_token", return_value="token")
    @patch("kb_orchestrator.service.git_sync._local_repo_slug", return_value=("18501404120", "cursor"))
    def test_preview_auth_failure_does_not_raise(
        self, _slug, _token, _stamp, api_get, _sleep
    ) -> None:
        api_get.side_effect = GitSyncError(
            "GitHub API 请求失败（401）",
            details="Bad credentials",
            code="github_api",
        )
        result = git_sync_manager._await_local_preview(
            Path("."),
            "abc1234def",
            since_iso="2026-10-22T00:00:00Z",
            wait_for_new_deploy=False,
        )
        self.assertFalse(result["preview_ok"])
        self.assertTrue(result["preview_fixable"])
        self.assertIn("解决预览", result["preview_message"])


if __name__ == "__main__":
    unittest.main()
