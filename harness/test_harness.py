"""Exercise the evidence, owner tier lock, auto-arm, and review-gate workflow in temporary Git copies."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import harness


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / 'source'
        self.root.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(self.root)], check=True)
        self.source = self.root / 'example.py'
        self.source.write_text('answer = 42\n')
        self.git_add('example.py')
        self.manifest = self.root / harness.MANIFEST
        self.define('from pathlib import Path; assert Path("example.py").read_text() == "answer = 42\\n"')
        self.session = 'session-1'
        self.event = {'hook_event_name': 'Stop', 'cwd': str(self.root), 'stop_hook_active': False,
                      'session_id': self.session}
        self.env = patch.dict(os.environ, XDG_STATE_HOME=str(self.folder / 'state'))
        self.env.start()
        self.addCleanup(self.env.stop)

    def git_add(self, name):
        subprocess.run(['/usr/bin/git', '-C', str(self.root), 'add', name], check=True)

    def define(self, code, task='T2 v1'):
        self.manifest.write_text(json.dumps({'task': task, 'checks': [
            {'id': 'worked-example', 'argv': ['/usr/bin/python3', '-c', code]}]}))

    def seed_review(self, root=None, *, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
                    base_model='gpt-6.2-astra', tier='t2', verdict='CLEAN', stage='code', tag=None, revision=None,
                    session=None):
        repo = (root or self.root).resolve()
        wt = harness.fingerprint(repo)
        rdir = harness.reviews_directory(repo, wt)
        rdir.mkdir(parents=True, exist_ok=True)
        suffix = tag or f'{family}-{base_model}-{len(list(rdir.glob("*.json")))}'
        report = self.folder / f'report-{suffix}.md'
        log = report.with_suffix('.md.log')
        report.write_text(f'**{verdict}**\nVerified.\n', encoding='utf-8')
        log.write_text('stderr log\n', encoding='utf-8')
        rec = {
            'repo_root': str(repo),
            'worktree': wt,
            'wrapper': wrapper,
            'mode': 'repo-readonly',
            'stage': stage,
            'provider_family': family,
            'model': model,
            'base_model': base_model,
            'tier': tier,
            'verdict': verdict,
            'packet_sha256': 'a' * 64,
            'report_path': str(report),
            'report_sha256': harness.sha(report.read_bytes()),
            'log_path': str(log),
            'started_at': time.time(),
            'timestamp': time.time(),
        }
        eff_session = self.session if session is None else session
        if eff_session:
            rec['session'] = eff_session
        if revision is not None:
            rec['revision'] = revision
        rfile = rdir / f'{int(time.time())}-{suffix}.json'
        rfile.write_text(json.dumps(rec), encoding='utf-8')
        return rfile, report

    def seed_full_t2_reviews(self, root=None, *, session=None):
        self.seed_review(root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', session=session)
        self.seed_review(root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high', base_model='claude-opus-5-5', session=session)
        self.seed_review(root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', session=session)

    def verify(self, *, seed_reviews=True, do_finish=False):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, self.session)
        harness.verify(self.root, approved, self.session)
        if seed_reviews:
            self.seed_full_t2_reviews(self.root)
        if do_finish:
            harness.finish(self.session, rev)
        return rev

    def test_edit_after_green_results_in_persistent_blocks_then_owner_notice(self):
        self.verify(do_finish=True)
        # Before stop, edit invalidates finished proof.
        self.source.write_text('answer = 41\n')
        for _ in range(harness.MAX_STOP_BLOCKS):
            self.assertEqual(harness.stop(self.event)['decision'], 'block')
        # After MAX_STOP_BLOCKS, emits visible owner warning instead of infinite loop.
        cap_reply = harness.stop({**self.event, 'stop_hook_active': True})
        self.assertIn('systemMessage', cap_reply)
        self.assertIn('НЕ закрыта', cap_reply['systemMessage'])

    def test_stop_blocks_without_finish_even_when_manual_is_empty(self):
        self.verify(seed_reviews=True, do_finish=False)
        res = harness.stop(self.event)
        self.assertEqual(res['decision'], 'block')
        self.assertIn('finish', res['reason'])

    def test_new_task_rejects_result_without_a_code_edit(self):
        self.verify(do_finish=True)
        original = json.loads(self.manifest.read_text())
        self.manifest.write_text(json.dumps({**original, 'task': 'T2 v2'}))
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_user_clarification_invalidates_evidence_with_unchanged_files(self):
        self.verify(do_finish=True)
        harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'new private criterion'})
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        self.assertNotIn('new private criterion', harness.binding_path(self.session).read_text())

    def test_removed_manifest_or_changed_handoff_directory_does_not_bypass_binding(self):
        self.verify(do_finish=True)
        new_cwd = {**self.event, 'cwd': str(self.folder)}
        self.manifest.unlink()
        self.assertEqual(harness.stop(new_cwd)['decision'], 'block')

    def test_wait_requires_reason_and_next_prompt_requires_current_evidence(self):
        self.verify(seed_reviews=False, do_finish=False)
        old_revision = harness.read_binding(self.session)['revision']
        harness.update_binding(self.session, waiting=True, expected=old_revision, reason='Quota exhausted')
        wait_resp = harness.stop(self.event)
        self.assertIn('Quota exhausted', wait_resp.get('systemMessage', ''))
        harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit'})
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        with self.assertRaisesRegex(harness.NotVerified, 'другой редакции'):
            harness.update_binding(self.session, waiting=True, expected=old_revision, reason='Stale')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_stop_rechecks_prompt_after_fingerprinting(self):
        rev_before = self.verify(do_finish=True)
        original = harness.fingerprint
        prompt_fired = []

        def fingerprint_and_prompt(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if not prompt_fired:
                prompt_fired.append(True)
                harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit'})
            return result

        with patch.object(harness, 'fingerprint', side_effect=fingerprint_and_prompt):
            res = harness.stop(self.event)
        self.assertEqual(len(prompt_fired), 1)
        # Stale Stop from turn 0 must NOT block or close the new turn 1; next Stop on turn 1 blocks!
        self.assertEqual(res, {})
        self.assertNotEqual(harness.read_binding(self.session)['revision'], rev_before)
        self.assertFalse(harness.read_session_state(self.session)['turn_closed'])
        res_turn1 = harness.stop(self.event)
        self.assertEqual(res_turn1['decision'], 'block')
        self.assertNotIn('TypeError', res_turn1.get('reason', ''))

    def test_finish_leaves_an_unrelated_later_turn_unbound_and_clears_owner_tier(self):
        harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'T2: do work'})
        self.assertEqual(harness.read_session_state(self.session)['owner_tier'], 't2')
        self.verify(do_finish=True)
        self.assertEqual(harness.stop(self.event), {})
        self.assertIsNone(harness.read_binding(self.session))
        self.assertIsNone(harness.read_session_state(self.session)['owner_tier'])
        harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'new question'})
        self.assertIsNone(harness.read_binding(self.session))
        self.assertEqual(harness.stop(self.event), {})

    def test_edit_after_finish_is_still_checked_by_stop(self):
        self.verify(do_finish=True)
        self.source.write_text('answer = 41\n')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_prompt_after_finish_is_still_checked_by_stop(self):
        self.verify(do_finish=True)
        harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit'})
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_manual_criterion_requires_observed_result_at_stop(self):
        settings = json.loads(self.manifest.read_text())
        self.manifest.write_text(json.dumps({**settings, 'manual': ['ui']}))
        rev = self.verify(seed_reviews=True, do_finish=False)
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        with self.assertRaises(harness.NotVerified):
            harness.finish(self.session, rev)
        evidence = self.folder / 'acceptance.json'
        snap = harness.fingerprint(self.root)[:12]
        observed = {'criterion': 'Opening the window', 'version': f'T2 v1 ({snap})', 'action': 'Open the app',
                    'observation': 'Window appeared', 'outcome': 'passed'}
        evidence.write_text(json.dumps({'ui': {**observed, 'version': 'Old build A without snapshot'}}))
        with self.assertRaisesRegex(harness.NotVerified, snap):
            harness.finish(self.session, rev, evidence)
        evidence.write_text(json.dumps({'ui': {**observed, 'observation': 'Application crashed', 'outcome': 'failed'}}))
        with self.assertRaises(harness.NotVerified):
            harness.finish(self.session, rev, evidence)
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        evidence.write_text(json.dumps({'ui': observed}))
        harness.finish(self.session, rev, evidence)
        good = evidence.read_text()
        evidence.write_text('{}')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        evidence.write_text(good)
        self.assertEqual(harness.stop(self.event), {})
        self.assertTrue(evidence.is_file())

    def test_verify_without_arg_uses_the_active_session(self):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, self.session)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.session):
            subprocess.run(['/usr/bin/python3', '-B', str(Path(harness.__file__).resolve()), 'verify',
                            '--repo', str(self.root), '--manifest-sha', approved], check=True,
                           capture_output=True)
        self.seed_full_t2_reviews(self.root)
        harness.finish(self.session, rev)
        self.assertEqual(harness.stop(self.event), {})

    def test_prompt_during_checks_prevents_new_receipt(self):
        def run_with_prompt(root, check):
            harness.hook({**self.event, 'hook_event_name': 'UserPromptSubmit'})
            return 0

        with patch.object(harness, 'execute', side_effect=run_with_prompt):
            with self.assertRaisesRegex(harness.NotVerified, 'новое указание'):
                self.verify(seed_reviews=False)
        self.assertFalse(harness.receipt_path(self.root, self.session).exists())

    def test_another_armed_session_keeps_its_own_current_evidence(self):
        self.verify(do_finish=True)
        other = 'session-2'
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev2 = harness.arm(self.root, approved, other)
        harness.verify(self.root, approved, other)
        # Strict session isolation: session-2 cannot close by piggybacking on session-1's reviews!
        with self.assertRaisesRegex(harness.NotVerified, '0/3'):
            harness.finish(other, rev2)
        self.seed_full_t2_reviews(self.root, session=other)
        harness.finish(other, rev2)
        self.assertEqual(harness.stop(self.event), {})
        self.assertEqual(harness.stop({**self.event, 'session_id': other}), {})

    def test_untracked_and_index_changes_invalidate_result(self):
        self.verify(do_finish=True)
        (self.root / 'support.py').write_text('another = 1\n')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        self.verify(do_finish=True)
        self.git_add('support.py')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_failed_repeat_invalidates_previously_green_evidence(self):
        flag = self.folder / 'dependency'
        flag.write_text('ok')
        self.define(f'from pathlib import Path; assert Path({str(flag)!r}).read_text() == "ok"')
        self.verify(do_finish=True)
        flag.write_text('failure')
        with self.assertRaisesRegex(harness.NotVerified, 'кодом'):
            self.verify(seed_reviews=False)
        self.assertEqual(harness.stop(self.event)['decision'], 'block')

    def test_writer_check_cannot_certify_changed_code(self):
        self.define('from pathlib import Path; Path("example.py").write_text("answer = 0\\n")')
        with self.assertRaisesRegex(harness.NotVerified, 'изменился'):
            self.verify(seed_reviews=False)
        self.assertFalse(harness.receipt_path(self.root, self.session).exists())

    def test_unapproved_manifest_is_never_executed(self):
        output = self.folder / 'ran'
        self.define(f'from pathlib import Path; Path({str(output)!r}).touch()')
        with self.assertRaisesRegex(harness.NotVerified, 'SHA'):
            harness.verify(self.root, '0' * 64)
        self.assertFalse(output.exists())

    def test_no_opt_in_does_nothing(self):
        self.manifest.unlink()
        self.assertEqual(harness.stop(self.event), {})

    def test_test_commands_and_fingerprint_use_same_git_context(self):
        other = self.folder / 'other'
        subprocess.run(['/usr/bin/git', 'init', '-q', str(other)], check=True)
        self.define('import subprocess; assert '
                    'subprocess.check_output(["/usr/bin/git", "rev-parse", "--absolute-git-dir"], '
                    f'text=True).strip() == {str(self.root / ".git")!r}')
        with patch.dict(os.environ, GIT_DIR=str(other / '.git'), GIT_WORK_TREE=str(other)):
            self.verify(do_finish=True)
            self.assertEqual(harness.stop(self.event), {})

    def test_size_limit_stops_before_checks(self):
        ran = self.folder / 'ran'
        self.define(f'from pathlib import Path; Path({str(ran)!r}).touch()')
        (self.root / 'big-untracked').write_bytes(bytes(2048))
        with patch.object(harness, 'MAX_SCAN_BYTES', 1024, create=True):
            with self.assertRaisesRegex(harness.NotVerified, 'предел'):
                self.verify(seed_reviews=False)
        self.assertFalse(ran.exists())

    def test_python_assert_is_not_disabled_by_parent_environment(self):
        self.define('assert False')
        with patch.dict(os.environ, PYTHONOPTIMIZE='2'):
            with self.assertRaisesRegex(harness.NotVerified, 'кодом'):
                self.verify(seed_reviews=False)
        self.assertFalse(harness.receipt_path(self.root, self.session).exists())

    def test_manifest_size_is_checked_before_running_commands(self):
        self.manifest.write_bytes(self.manifest.read_bytes() + b' ' * 70000)
        with self.assertRaisesRegex(harness.NotVerified, 'предел размера'):
            self.verify(seed_reviews=False)

    def test_manifest_cannot_be_reopened_through_a_new_symlink(self):
        outside = self.folder / 'external'
        self.define(f'from pathlib import Path; p=Path({harness.MANIFEST!r}); '
                    f'q=Path({str(outside)!r}); q.write_bytes(p.read_bytes()); p.unlink(); p.symlink_to(q)')
        with self.assertRaisesRegex(harness.NotVerified, 'обычным файлом'):
            self.verify(seed_reviews=False)
        self.assertFalse(harness.receipt_path(self.root, self.session).exists())

    def test_timeout_terminates_process_group(self):
        marker = self.folder / 'child-output'
        child = f'import time; from pathlib import Path; time.sleep(1.5); Path({str(marker)!r}).touch()'
        self.define(f'import subprocess; subprocess.Popen(["/usr/bin/python3", "-c", {child!r}]).wait()')
        description = json.loads(self.manifest.read_text())
        description['checks'][0]['timeout'] = 1
        self.manifest.write_text(json.dumps(description))
        with self.assertRaises(harness.NotVerified) as ctx:
            self.verify(seed_reviews=False)
        self.assertIn('worked-example', str(ctx.exception))
        self.assertIn('.log', str(ctx.exception))
        time.sleep(.7)
        self.assertFalse(marker.exists())
        self.assertFalse(harness.receipt_path(self.root, self.session).exists())

    def test_antigravity_preinvocation_fully_idle_and_persistent_stop_blocks(self):
        ag_session = 'conv-ag-1'
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev0 = harness.arm(self.root, approved, ag_session)
        # First PreInvocation in same turn records hash without breaking arm.
        self.assertEqual(harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_session,
            'lastUserInput': 'T2: do work', 'modelName': 'gemini-4-neon-xhigh',
        }), {})
        self.assertEqual(harness.read_binding(ag_session)['revision'], rev0)
        harness.verify(self.root, approved, ag_session)
        # Subsequent tool-loop PreInvocation with same prompt does not invalidate revision.
        self.assertEqual(harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_session,
            'lastUserInput': 'T2: do work', 'modelName': 'gemini-4-neon-xhigh',
        }), {})
        self.assertEqual(harness.read_binding(ag_session)['revision'], rev0)
        # fullyIdle=False (background task running) must NOT block or burn stop_blocks.
        stop_bg = {'hookEventName': 'Stop', 'conversationId': ag_session,
                   'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False, 'continuationActive': False}
        self.assertEqual(harness.hook(stop_bg), {})
        self.assertEqual(harness.read_session_state(ag_session)['stop_blocks'], 0)
        # Edit after green -> Stop keeps blocking up to MAX_STOP_BLOCKS even when continuationActive=True!
        self.source.write_text('answer = 99\n')
        stop_ev = {'hookEventName': 'Stop', 'conversationId': ag_session,
                   'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True, 'continuationActive': True}
        for _ in range(harness.MAX_STOP_BLOCKS):
            self.assertEqual(harness.hook(stop_ev)['decision'], 'continue')
        # Exceeding cap sets needs_owner and lets turn exit cleanly without infinite loop.
        self.assertEqual(harness.hook(stop_ev), {})
        self.assertTrue(harness.read_session_state(ag_session)['needs_owner'])
        # Next user prompt injects owner-visible warning about unverified prior turn and advances revision.
        pre_next = harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_session,
            'lastUserInput': 'T2: do work', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertIn('injectSteps', pre_next)
        self.assertNotEqual(harness.read_binding(ag_session)['revision'], rev0)
        # USER_CANCELED is never blocked and marks turn closed.
        self.assertEqual(harness.hook({**stop_ev, 'terminationReason': 'USER_CANCELED'}), {})

    def test_post_tool_use_run_command_does_not_wipe_finish_or_wait(self):
        ag = 'conv-finish-shell'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: edit and finish', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        self.source.write_text('answer = 42\n# comment\n')
        self.define('from pathlib import Path; assert "42" in Path("example.py").read_text()')
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, ag)
        harness.verify(self.root, approved, ag)
        self.seed_full_t2_reviews(self.root, session=ag)
        harness.finish(ag, rev)
        # PostToolUse for run_command right after finish MUST NOT wipe finish!
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag, 'cwd': str(self.root),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'harness.py finish'}},
        })
        self.assertEqual(harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag, 'cwd': str(self.root),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})
        # author_families MUST be cleared after task close (Kimi #9).
        self.assertEqual(harness.read_session_state(ag)['author_families'], [])

        # Same invariant for wait --reason followed by PostToolUse(run_command).
        ag2 = 'conv-wait-shell'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag2,
            'lastUserInput': 'T2: edit and wait', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        self.source.write_text('answer = 42\n# wait test\n')
        rev2 = harness.arm(self.root, approved, ag2)
        harness.update_binding(ag2, waiting=True, expected=rev2, reason='Quota limit')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag2, 'cwd': str(self.root),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'harness.py wait'}},
        })
        self.assertTrue(harness.read_binding(ag2)['waiting'])
        self.assertEqual(harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag2, 'cwd': str(self.root),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})

    def test_modified_manifest_reapproval_survives_new_prompt_and_tier_upgrade_syncs_binding(self):
        ag = 'conv-reapproval-upgrade'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T1: tiny helper', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })
        self.assertEqual(harness.read_binding(ag)['tier'], 't1')
        # Owner upgrades T1 -> T2 on next turn -> active binding tier MUST upgrade to t2 atomically!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: full audit needed', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        self.assertEqual(harness.read_binding(ag)['tier'], 't2')
        # Edit manifest -> flagged for reapproval -> new user prompt + code edit MUST NOT clear reapproval!
        self.manifest.write_text(json.dumps({
            'task': 'weakened', 'checks': [{'id': 'noop', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }))
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.manifest)}},
        })
        self.assertTrue(harness.read_binding(ag)['repos'][str(self.root.resolve())]['manifest_needs_reapproval'])
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'продолжай', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })
        self.assertTrue(harness.read_binding(ag)['repos'][str(self.root.resolve())]['manifest_needs_reapproval'])

    def test_ask_question_exact_index_matching_and_t0_strict_allowlist_through_stop(self):
        ag = 'conv-ask-t0'
        transcript = self.folder / 'tr_exact.jsonl'
        # Q1 asks tier (A1: T2), Q2 asks hardware timer (A2: T1) -> MUST lock t2, NOT t1!
        transcript.write_text(
            json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                    {'question': 'Какой тир задачи (T2/T1)?'},
                    {'question': 'Какой аппаратный таймер использовать?'},
                ]}}],
            }) + '\n' + json.dumps({
                'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2\nA2: T1\n',
            }) + '\n',
            encoding='utf-8',
        )
        tier, step, _, _ = harness.read_transcript_metadata(str(transcript))
        self.assertEqual(tier, 't2')
        self.assertEqual(step, 2)
        # Ambiguous answer 'T1 или T2?' MUST return None!
        transcript.write_text(
            json.dumps({
                'step_index': 5, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n' + json.dumps({
                'step_index': 6, 'type': 'GENERIC', 'content': 'A1: T1 или T2?\n',
            }) + '\n',
            encoding='utf-8',
        )
        tier2, _, _, _ = harness.read_transcript_metadata(str(transcript))
        self.assertIsNone(tier2)

        # T0 strictly blocks requirements.txt and CMakeLists.txt, while allowing README.md all the way through Stop!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T0: поправь опечатку в README', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        for forbidden in ('requirements.txt', 'CMakeLists.txt'):
            self.assertEqual(harness.hook({
                'hookEventName': 'PreToolUse', 'conversationId': ag,
                'toolCall': {'name': 'write_file', 'args': {'Path': str(self.root / forbidden)}},
            })['decision'], 'deny', msg=forbidden)
        readme = self.root / 'README.md'
        readme.write_text('clean typo fix\n')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(readme)}},
        })['decision'], 'allow')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(readme)}},
        })
        # Stop MUST return {} cleanly (NOT escalate allowed README.md edit to T2) AND clear ephemeral T0!
        self.assertEqual(harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag, 'cwd': str(self.root),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})
        self.assertIsNone(harness.read_session_state(ag)['owner_tier'])
        # Start a new T0 turn and mutate example.py -> Stop MUST block with tier violation naming example.py!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T0: ещё правка README', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        self.source.write_text('answer = 0\n')
        res_t0_viol = harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag, 'cwd': str(self.root),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        })
        self.assertEqual(res_t0_viol['decision'], 'continue')
        self.assertIn('example.py', res_t0_viol['reason'])

    def test_pretool_mutating_shell_deleted_manifest_and_corrupt_session_fail_closed(self):
        ag = 'conv-shell-fail'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'посмотри код', 'modelName': 'gemini-4-neon-xhigh',
            'cwd': str(self.root),
        })
        # Read-only shell command allowed before tier lock, mutating shell command DENIED!
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag, 'cwd': str(self.root),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git status'}},
        })['decision'], 'allow')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag, 'cwd': str(self.root),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'sed -i s/42/0/ example.py'}},
        })['decision'], 'deny')
        # Deleting .quality-harness.json on an unarmed watched repo MUST block Stop!
        self.manifest.unlink()
        res_del = harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag, 'cwd': str(self.root),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        })
        self.assertEqual(res_del['decision'], 'continue')
        self.assertIn('удалён', res_del['reason'])

        # Corrupt session.json when active.json exists MUST fail closed!
        self.define('assert True')
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        harness.arm(self.root, approved, 'corrupt-session-json')
        harness.session_state_path('corrupt-session-json').write_text('{bad session json')
        res_corrupt = harness.hook({
            'hookEventName': 'Stop', 'conversationId': 'corrupt-session-json',
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        })
        self.assertEqual(res_corrupt['decision'], 'continue')

    def test_stage_plan_ignored_immutable_block_without_tmp_log_and_model_family_branches(self):
        # Verify all model_family branches directly (kills mutation blind spots).
        self.assertEqual(harness.model_family('claude-opus-5-5-high'), 'anthropic')
        self.assertEqual(harness.model_family('gemini-4-carbon-high'), 'google')
        self.assertEqual(harness.model_family('gpt-6.2-astra'), 'openai')
        self.assertEqual(harness.model_family('kimi-code/k3.1-pro'), 'moonshot')
        self.assertIsNone(harness.model_family('auto'))
        self.assertIsNone(harness.model_family('custom-model'))

        wt = harness.fingerprint(self.root)
        # Seed 3 CLEAN plan-stage receipts -> MUST NOT satisfy code closure!
        for fam, wrap, mod, base in (
            ('openai', 'codex-review', 'gpt-6.2-astra', 'gpt-6.2-astra'),
            ('anthropic', 'gemini-review', 'claude-opus-5-5-high', 'claude-opus-5-5'),
            ('moonshot', 'kimi-review', 'kimi-code/k3.1-pro', 'k3.1-pro'),
        ):
            rfile, _ = self.seed_review(wrapper=wrap, family=fam, model=mod, base_model=base, tag=f'plan-{fam}')
            rec = json.loads(rfile.read_text(encoding='utf-8'))
            rec['stage'] = 'plan'
            rfile.write_text(json.dumps(rec), encoding='utf-8')
        with self.assertRaisesRegex(harness.NotVerified, '0/3'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])

        # Seed 3 CLEAN code receipts + 1 T1 BLOCK receipt whose /tmp report AND log are deleted -> MUST STILL BLOCK!
        self.seed_full_t2_reviews(self.root)
        _, blk_report = self.seed_review(
            wrapper='codex-review', family='openai', model='gpt-6.2-sol', base_model='gpt-6.2-sol',
            tier='t1', verdict='BLOCK', tag='t1-deleted-blk',
        )
        blk_report.unlink()
        blk_report.with_suffix('.md.log').unlink()
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])

    def test_reviewer_env_flag_makes_all_hooks_noop(self):
        with patch.dict(os.environ, {harness.REVIEWER_ENV_FLAG: '1'}):
            self.assertEqual(harness.hook({
                'hookEventName': 'PreInvocation', 'conversationId': 'rev-1', 'lastUserInput': 'audit',
            }), {})
            self.assertEqual(harness.hook({
                'hookEventName': 'PreToolUse', 'conversationId': 'rev-1',
                'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            }), {})
            self.assertEqual(harness.hook({
                'hookEventName': 'Stop', 'conversationId': 'rev-1', 'terminationReason': 'NO_TOOL_CALL',
            }), {})

    def test_owner_tier_parser_ignores_prose_and_ambiguous_mentions(self):
        for prose in (
            'Исправь баг таймера T0 в прошивке',
            'Поправь правило для T0 в AGENTS.md',
            'Не T1, а T2 пожалуйста',
            'Сравни T0/T1/T2',
            'Обычный вопрос без тира',
        ):
            self.assertIsNone(harness.parse_owner_tier_directive(prose), msg=prose)
        self.assertEqual(harness.parse_owner_tier_directive('т2'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('T1.'), 't1')
        self.assertEqual(harness.parse_owner_tier_directive('да, делаем т2'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('T2: исправь парсер'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('[T1] скрипт вывода'), 't1')

    def test_pretool_denies_until_tier_locked_via_ask_question_and_t0_allowlist(self):
        ag = 'conv-pretool'
        transcript = self.folder / 'transcript.jsonl'
        transcript.write_text('', encoding='utf-8')
        # First PreInvocation injects Turn-1 reminder because owner_tier is None.
        pre = harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'Исправь example.py', 'modelName': 'auto',
            'transcriptPath': str(transcript),
        })
        self.assertIn('injectSteps', pre)
        # PreToolUse allows edits OUTSIDE .quality-harness.json repos (e.g., scratch file).
        scratch_file = self.folder / 'notes.md'
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'write_file', 'args': {'Path': str(scratch_file)}},
            'transcriptPath': str(transcript),
        })['decision'], 'allow')
        # PreToolUse DENIES edits inside repo with .quality-harness.json until owner confirms tier!
        denied = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })
        self.assertEqual(denied['decision'], 'deny')
        # Owner answers ask_question with T0 in transcript -> code edit STILL denied, README.md allowed!
        transcript.write_text(
            json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи (T2/T1/T0)?'}]}}],
            }) + '\n' + json.dumps({
                'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T0 — правка опечатки\n',
            }) + '\n',
            encoding='utf-8',
        )
        denied_t0_code = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })
        self.assertEqual(denied_t0_code['decision'], 'deny')
        self.assertIn('google', harness.read_session_state(ag)['author_families'])
        readme = self.root / 'README.md'
        readme.write_text('hello\n')
        allowed_t0_doc = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(readme)}},
            'transcriptPath': str(transcript),
        })
        self.assertEqual(allowed_t0_doc['decision'], 'allow')
        # PostToolUse for allowed T0 doc edit must NOT arm quality-harness!
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(readme)}},
            'transcriptPath': str(transcript),
        })
        self.assertIsNone(harness.read_binding(ag))
        # Owner upgrades to T2 via ask_question -> code edit allowed & auto-armed!
        with transcript.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 3, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи T2/T1?'}]}}],
            }) + '\n' + json.dumps({
                'step_index': 4, 'type': 'GENERIC', 'content': 'A1: (Recommended) T2 — полный цикл\n',
            }) + '\n')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })['decision'], 'allow')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })
        binding = harness.read_binding(ag)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['tier'], 't2')

    def test_arm_rejects_unconfirmed_t1_and_t0_even_when_unarmed(self):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        with self.assertRaisesRegex(harness.NotVerified, 'подтверждения владельца'):
            harness.arm(self.root, approved, 'unconfirmed-sess', tier='t1')
        with self.assertRaisesRegex(harness.NotVerified, 'подтверждения владельца'):
            harness.arm(self.root, approved, 'unconfirmed-sess', tier='t0')
        # Once owner explicitly confirms T1, arm --tier t1 succeeds!
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': 't1-sess', 'prompt': 'T1: tiny helper'})
        rev = harness.arm(self.root, approved, 't1-sess', tier='t1')
        self.assertTrue(rev)
        self.assertEqual(harness.read_binding('t1-sess')['tier'], 't1')

    def test_multi_repo_post_tool_use_and_modified_manifest_requires_reapproval(self):
        repo2 = self.folder / 'repo2'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        (repo2 / 'b.py').write_text('x = 1\n')
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'add', 'b.py'], check=True)
        (repo2 / harness.MANIFEST).write_text(json.dumps({
            'task': 'R2 v1',
            'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'assert True']}],
        }))
        ag = 'conv-multi'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: edit both repos', 'modelName': 'gemini-4-neon-xhigh',
            'workspacePaths': [str(self.root), str(repo2)],
        })
        # Edit Repo 1 then Repo 2 -> BOTH must remain bound in active.json!
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo2 / 'b.py')}}})
        binding = harness.read_binding(ag)
        self.assertEqual(set(binding['repos'].keys()), {str(self.root.resolve()), str(repo2.resolve())})
        # Editing .quality-harness.json in repo2 must flag manifest_needs_reapproval (cannot weaken silently)!
        (repo2 / harness.MANIFEST).write_text(json.dumps({
            'task': 'weakened', 'checks': [{'id': 'noop', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }))
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo2 / harness.MANIFEST)}}})
        self.assertTrue(harness.read_binding(ag)['repos'][str(repo2.resolve())]['manifest_needs_reapproval'])

    def test_review_gate_effort_dedup_cross_family_and_immutable_block(self):
        wt = harness.fingerprint(self.root)
        # 1) Effort variants of same Google model (neon-xhigh + neon-high) must dedup to 1 base model!
        self.seed_review(family='google', wrapper='gemini-review', model='gemini-4-neon-xhigh', base_model='gemini-4-neon', tag='n1')
        self.seed_review(family='google', wrapper='gemini-review', model='gemini-4-neon-high', base_model='gemini-4-neon', tag='n2')
        self.seed_review(family='moonshot', wrapper='kimi-review', model='kimi-code/k3.1-pro', base_model='k3.1-pro', tag='k1')
        with self.assertRaisesRegex(harness.NotVerified, '2/3'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        # Adding Anthropic Opus gives 3 distinct base models across 3 families (2 cross-family from google) -> PASS!
        self.seed_review(family='anthropic', wrapper='gemini-review', model='claude-opus-5-5-high', base_model='claude-opus-5-5', tag='c1')
        harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        # If author switched models and ALSO used anthropic in same session -> only 1 cross-family (moonshot) -> FAIL!
        with self.assertRaisesRegex(harness.NotVerified, '1/2'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google', 'anthropic'])
        # 2) T1 accepts kimi-review (tier='t2') as cross-family for google author, rejects self-family!
        harness.check_reviews(self.root, wt, 't1', author_families=['google'])
        # 3) Immutable BLOCK: adding a BLOCK receipt poisons unchanged worktree even when 3 CLEAN exist!
        self.seed_review(family='openai', wrapper='codex-review', model='gpt-6.2-astra', base_model='gpt-6.2-astra', verdict='BLOCK', tag='blk')
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])

    def test_corrupt_binding_fails_closed_while_unarmed_is_noop(self):
        unarmed = {'hookEventName': 'Stop', 'conversationId': 'never-armed', 'terminationReason': 'NO_TOOL_CALL'}
        self.assertEqual(harness.hook(unarmed), {})
        path = harness.binding_path('corrupt-sess')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{bad json')
        res = subprocess.run(
            ['/usr/bin/python3', '-B', str(Path(harness.__file__).resolve()), 'hook'],
            input=json.dumps({'hookEventName': 'Stop', 'conversationId': 'corrupt-sess', 'terminationReason': 'NO_TOOL_CALL'}),
            text=True, capture_output=True, check=True,
        )
        out = json.loads(res.stdout)
        self.assertEqual(out.get('decision'), 'continue')

    def test_submodule_content_change_is_detected_and_uninitialized_rejected(self):
        sub_src = self.folder / 'sub-origin'
        sub_src.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(sub_src)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(sub_src), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(sub_src), 'config', 'user.name', 'T'], check=True)
        (sub_src / 'mod.py').write_text('x = 1\n')
        subprocess.run(['/usr/bin/git', '-C', str(sub_src), 'add', 'mod.py'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(sub_src), 'commit', '-q', '-m', 'init'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(self.root), '-c', 'protocol.file.allow=always',
                        'submodule', '-q', 'add', str(sub_src), 'sub'], check=True)
        self.verify(do_finish=True)
        (self.root / 'sub' / 'mod.py').write_text('x = 2\n')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        self.verify(do_finish=True)
        (self.root / 'sub' / 'mod.py').write_text('x = 3\n')
        self.assertEqual(harness.stop(self.event)['decision'], 'block')
        import shutil
        shutil.rmtree(self.root / 'sub')
        (self.root / 'sub').mkdir()
        with self.assertRaisesRegex(harness.NotVerified, 'Подмодуль не инициализирован'):
            harness.fingerprint(self.root)
        subprocess.run(['/usr/bin/git', 'init', '-q', str(self.root / 'sub')], check=True)
        with self.assertRaises(harness.NotVerified):
            harness.fingerprint(self.root)

    def test_conflicting_session_env_vars_are_rejected_and_cli_wait_requires_reason(self):
        script = str(Path(harness.__file__).resolve())
        env = {**os.environ, 'AGENT_SESSION_ID': 'sess-a', 'CODEX_THREAD_ID': 'sess-b'}
        res = subprocess.run(
            ['/usr/bin/python3', '-B', script, 'status'],
            env=env, text=True, capture_output=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('Конфликт', res.stderr)

        rev = self.verify(seed_reviews=False, do_finish=False)
        res_wait = subprocess.run(
            ['/usr/bin/python3', '-B', script, 'wait', '--session', self.session, '--revision', rev],
            env={**os.environ, 'XDG_STATE_HOME': str(self.folder / 'state')},
            text=True, capture_output=True,
        )
        self.assertNotEqual(res_wait.returncode, 0)
        self.assertIn('--reason', res_wait.stderr)

    def test_failed_check_preserves_private_log_and_reports_path(self):
        bad_manifest = {
            'task': 'fail-log',
            'checks': [{
                'id': 'failing-check',
                'argv': ['/usr/bin/python3', '-c', 'import sys; print("DIAG_STDOUT"); print("DIAG_STDERR", file=sys.stderr); sys.exit(3)'],
                'timeout': 15,
            }],
            'manual': [],
        }
        self.manifest.write_text(json.dumps(bad_manifest))
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        with self.assertRaises(harness.NotVerified) as ctx:
            harness.verify(self.root, approved)
        msg = str(ctx.exception)
        self.assertIn('Лог: ', msg)
        log_path = Path(msg.split('Лог: ', 1)[1].strip())
        self.assertTrue(log_path.is_file())
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)
        text = log_path.read_text(encoding='utf-8')
        self.assertIn('DIAG_STDOUT', text)
        self.assertIn('DIAG_STDERR', text)

    def test_stale_last_user_input_never_downgrades_ask_question_t2(self):
        ag = 'conv-stale-prompt'
        transcript = self.folder / 'stale-transcript.jsonl'
        transcript.write_text('', encoding='utf-8')
        # Owner starts with T1 prompt.
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T1: маленький скрипт', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(transcript),
        })
        self.assertEqual(harness.read_session_state(ag)['owner_tier'], 't1')
        # Owner upgrades to T2 via ask_question while lastUserInput stays 'T1: маленький скрипт'.
        transcript.write_text(
            json.dumps({
                'step_index': 5, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи (T2/T1)?'}]}}],
            }) + '\n' + json.dumps({
                'step_index': 6, 'type': 'GENERIC', 'content': 'A1: (Recommended) T2 — полный цикл\n',
            }) + '\n',
            encoding='utf-8',
        )
        # Subsequent PreToolUse/PostToolUse still carry the stale lastUserInput='T1: ...'
        res = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'lastUserInput': 'T1: маленький скрипт',
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })
        self.assertEqual(res['decision'], 'allow')
        self.assertEqual(harness.read_session_state(ag)['owner_tier'], 't2')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'lastUserInput': 'T1: маленький скрипт',
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
            'transcriptPath': str(transcript),
        })
        self.assertEqual(harness.read_binding(ag)['tier'], 't2')
        # Re-invoking PreInvocation on same turn with stale lastUserInput still keeps T2!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T1: маленький скрипт', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(transcript),
        })
        self.assertEqual(harness.read_session_state(ag)['owner_tier'], 't2')
        self.assertEqual(harness.read_binding(ag)['tier'], 't2')

    def test_transcript_task_isolation_parallel_steps_boundaries_and_negation(self):
        # Word boundaries: 'тестировать' must NOT trigger 'тир'; negated replies must return None!
        self.assertIsNone(harness.parse_owner_tier_directive('Пока не подтверждаю T1'))
        self.assertIsNone(harness.parse_owner_tier_directive('не T2, подожди'))
        # Combined Stage 0 answers on Codex/chat and negative constraints AFTER tier prefix must parse cleanly:
        self.assertEqual(harness.parse_owner_tier_directive('T1, вариант А'), 't1')
        self.assertEqual(harness.parse_owner_tier_directive('T2. Исправь парсер'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('T2: исправь баг, не трогая VPN и без лишних обёрток'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('1) T1\n2) Вариант Б'), 't1')
        self.assertEqual(harness.parse_owner_tier_directive('T0. Поправь README'), 't0')

        ag = 'conv-task-iso'
        transcript = self.folder / 'iso-transcript.jsonl'
        # Task 1: Claude model runs ask_question followed by 4 parallel tool steps before GENERIC answer!
        steps = [
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'claude-opus-5-5-high',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': 'Какой тир задачи (T2/T1)?'},
                 {'question': 'Нужно ли тестировать на стенде?'},
             ]}}]},
            {'step_index': 2, 'type': 'TOOL_RESULT', 'content': 'read1'},
            {'step_index': 3, 'type': 'TOOL_RESULT', 'content': 'read2'},
            {'step_index': 4, 'type': 'GENERIC', 'content': 'A1: unrelated text without tier'},
            {'step_index': 5, 'type': 'TOOL_RESULT', 'content': 'read3'},
            {'step_index': 6, 'type': 'GENERIC', 'content': 'A1: T2 — полный цикл\nA2: да, тестировать\n'},
        ]
        transcript.write_text('\n'.join(json.dumps(s) for s in steps) + '\n', encoding='utf-8')
        t_tier, t_step, fams, max_step = harness.read_transcript_metadata(str(transcript))
        self.assertEqual(t_tier, 't2')
        self.assertEqual(t_step, 6)
        self.assertEqual(fams, {'anthropic'})
        self.assertEqual(max_step, 6)

        # Complete Task 1 via harness and close Stop -> task_start_step advances to 6!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'Задача 1', 'modelName': 'auto', 'transcriptPath': str(transcript),
        })
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, ag)
        harness.verify(self.root, approved, ag)
        self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', tag='i1', session=ag)
        self.seed_review(self.root, wrapper='gemini-review', family='google', model='gemini-4-carbon-high', base_model='gemini-4-carbon', tag='i2', session=ag)
        self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', tag='i3', session=ag)
        harness.finish(ag, rev)
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag, 'terminationReason': 'NO_TOOL_CALL',
            'transcriptPath': str(transcript),
        }), {})
        closed_state = harness.read_session_state(ag)
        self.assertEqual(closed_state['task_start_step'], 6)
        self.assertEqual(closed_state['author_families'], [])

        # Task 2 uses ONLY google model; old anthropic model from step 1 must NOT bleed in!
        with transcript.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 7, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T1: Задача 2', 'modelName': 'auto', 'transcriptPath': str(transcript),
        })
        self.assertEqual(harness.read_session_state(ag)['author_families'], ['google'])

    def test_fully_idle_false_closes_when_ready_and_no_wakeup_spam(self):
        ag = 'conv-daemon'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: with daemon', 'modelName': 'gemini-4-neon-xhigh',
        })
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, ag)
        harness.verify(self.root, approved, ag)
        # While NOT finished and fullyIdle=False (background reviewers running) -> no stop_blocks, no needs_owner spam!
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False,
        }), {})
        self.assertFalse(harness.read_session_state(ag)['needs_owner'])
        same_turn = harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: with daemon', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertEqual(same_turn, {})
        # Explicit wait + fullyIdle=False must NOT mark turn_closed so background wakeup preserves waiting=True!
        harness.update_binding(ag, waiting=True, expected=rev, reason='Waiting on quota')
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False,
        }), {})
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: with daemon', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertTrue(harness.read_binding(ag)['waiting'])
        # Clear wait via new user turn, re-verify + seed reviews + finish -> Stop closes cleanly even with fullyIdle=False!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'Продолжай', 'modelName': 'gemini-4-neon-xhigh',
        })
        new_rev = harness.read_binding(ag)['revision']
        harness.verify(self.root, approved, ag)
        self.seed_full_t2_reviews(self.root, session=ag)
        harness.finish(ag, new_rev)
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False,
        }), {})
        self.assertIsNone(harness.read_binding(ag))

    def test_unarmed_stop_clears_ephemeral_t0_t1_and_external_symlink_caught(self):
        ag = 'conv-ephemeral'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T1: быстрый вопрос без правок', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertEqual(harness.read_session_state(ag)['owner_tier'], 't1')
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})
        self.assertIsNone(harness.read_session_state(ag)['owner_tier'])

        # External symlink outside repo pointing to self.source inside repo MUST be caught by PreToolUse & PostToolUse!
        ext_link = self.folder / 'linked_example.py'
        ext_link.symlink_to(self.source)
        denied = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext_link)}},
        })
        self.assertEqual(denied['decision'], 'deny')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: via symlink', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext_link)}},
        })['decision'], 'allow')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext_link)}},
        })
        self.assertIn(str(self.root.resolve()), harness.read_binding(ag)['repos'])

    def test_pretool_fail_closed_and_quote_aware_command_analyzer(self):
        ag = 'conv-failclosed'
        # 1) Missing conversationId in repo -> deny!
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse',
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })['decision'], 'deny')
        # 2) Corrupt active.json -> PreToolUse denies fail-closed!
        bpath = harness.binding_path(ag)
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text('{corrupt')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })['decision'], 'deny')
        bpath.unlink()
        # 3) Corrupt session.json is NEVER overwritten by mark_turn_state!
        spath = harness.session_state_path(ag)
        spath.write_text('{corrupt-session')
        b1 = harness.mark_turn_state(ag, increment_blocks=True)
        self.assertEqual(b1, 1)
        self.assertEqual(spath.read_text(), '{corrupt-session')
        spath.unlink()
        # 4) Strict fail-closed read-only shell allowlist: newlines, subshells, loops, #, /tmp/.., unknown tools DENIED!
        for mut_cmd in (
            'touch new.py',
            'bash -c "rm example.py"',
            'echo x > example.py',
            f'cd {self.root}\nsed -i s/a/b/ example.py',
            '(rm example.py)',
            'for f in *.py; do sed -i s/a/b/ "$f"; done',
            'echo a#b > example.py',
            'xargs rm',
            'env -i rm example.py',
            'ruff format .',
            'black .',
            'python3 -c "assert 2 > 1" >/dev/null 2>&1',
            f'echo x > /tmp/..{self.source}',
            './git status',
            'sort -o example.py /dev/null',
            'uniq /dev/null example.py',
            'tree -o example.py',
            'fd . -x rm',
            'rg --pre sh foo',
            'sed "s/a/b/" example.py',
            'git -c core.fsmonitor=evil status',
            'git -ccore.fsmonitor=/tmp/evil status',
            'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=/tmp/evil git status',
            'git diff --output=example.py',
            'git grep -Osh foo',
            'git grep -nOsh foo',
            'git grep --open-files-in-pager=sh foo',
            'git symbolic-ref HEAD refs/heads/x',
            'ruff check .',
            'ruff check --add-noqa .',
            'sort -uo example.py example.py',
            'uniq - example.py',
            'echo hi > out.txt',
        ):
            self.assertTrue(harness._command_is_mutating(mut_cmd), msg=mut_cmd)
        for ro_cmd in (
            'git grep tee',
            'LC_ALL=C git status',
            'rg "a -> b" src/',
            'rg "a -> b" src/ >/dev/null 2>&1',
            'git status && ls -la',
            'ruff check --no-fix .',
            'find . -name "*.py"',
        ):
            self.assertFalse(harness._command_is_mutating(ro_cmd), msg=ro_cmd)
        # /tmp/.. traversal and /tmp symlink into repo MUST still resolve to self.root!
        repos_found, truncated = harness._command_target_manifest_repos(f'cp x /tmp/..{self.source}', [])
        self.assertIn(self.root.resolve(), repos_found)
        self.assertFalse(truncated)
        # >32 unique path tokens MUST set truncated=True and cause PreToolUse to DENY fail-closed!
        many_paths = ' '.join(f'/nonexistent/p{i}' for i in range(40))
        _, is_trunc = harness._command_target_manifest_repos(f'cp {many_paths} out', [])
        self.assertTrue(is_trunc)
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'cp {many_paths} out'}},
        })['decision'], 'deny')
        # 5) run_command targeting workspacePaths without cwd is still caught by PreToolUse!
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'workspacePaths': [str(self.root)],
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'touch a.py'}},
        })['decision'], 'deny')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'workspacePaths': [str(self.root)],
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'rg "a -> b" example.py'}},
        })['decision'], 'allow')
        # 6) notebook_edit with notebook_path or missing path fails closed (DENY)!
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'notebook_edit', 'args': {'notebook_path': str(self.root / 'nb.ipynb')}},
        })['decision'], 'deny')
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag,
            'toolCall': {'name': 'notebook_edit', 'args': {}},
        })['decision'], 'deny')

    def test_t0_staging_caught_and_external_dirty_snapshot_keeps_session_small(self):
        ag = 'conv-t0-stage'
        # Pre-existing dirty file before T0 turn.
        self.source.write_text('answer = 99\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T0: only README', 'modelName': 'gemini-4-neon-xhigh',
            'workspacePaths': [str(self.root)],
        })
        # Session file stays small because dirty snapshot is stored in dirty-*.json sidecar!
        self.assertTrue(harness.dirty_snapshot_path(ag, self.root).is_file())
        self.assertLess(harness.session_state_path(ag).stat().st_size, 4096)
        self.assertEqual(harness._check_t0_changed_files(self.root, ag), [])
        # Staging the pre-existing dirty example.py under T0 changes status_xy & index_meta -> MUST be caught!
        self.git_add('example.py')
        self.assertIn('example.py', harness._check_t0_changed_files(self.root, ag))

    def test_review_schema_block_precedence_revision_match_and_independent_locks(self):
        wt = harness.fingerprint(self.root)
        # 1) Malformed empty {} receipt is a hard blocker even alongside 3 CLEAN receipts!
        self.seed_full_t2_reviews(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        bad = rdir / '000-empty.json'
        bad.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(harness.NotVerified, 'неполная схема'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        bad.unlink()
        # 2) T1 BLOCK receipt with deleted /tmp report MUST STILL block T2!
        blk_file, blk_report = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-sol',
            base_model='gpt-6.2-sol', tier='t1', verdict='BLOCK', tag='t1blk',
        )
        blk_report.unlink()
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        blk_file.unlink()
        # 3) Multi-turn task receipts survive revision change on unchanged worktree; require_results_review enforces stage=results!
        rdir_clean = harness.reviews_directory(self.root, wt)
        for f in rdir_clean.glob('*.json'):
            f.unlink()
        self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', tag='r1')
        self.seed_review(self.root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high', base_model='claude-opus-5-5', tag='r2')
        self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', tag='r3')
        harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        with self.assertRaisesRegex(harness.NotVerified, 'stage results'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], require_results_review=True)
        # Adding a cross-family stage=results receipt satisfies require_results_review=True!
        res_file, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='results', verdict='CLEAN', tag='res1',
        )
        harness.check_reviews(self.root, wt, 't2', author_families=['google'], require_results_review=True)
        # A stage=results BLOCK receipt MUST block even when require_results_review=False!
        res_blk, _ = self.seed_review(
            self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro',
            base_model='k3.1-pro', stage='results', verdict='BLOCK', tag='resblk',
        )
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], require_results_review=False)
        res_file.unlink()
        res_blk.unlink()
        # 4) reviews.lock is independent of verify.lock!
        with harness.exclusive(harness.receipt_path(self.root)):
            with harness.exclusive(harness.reviews_lock_path(self.root), blocking=False):
                pass

    def test_multi_repo_single_finish_and_wait_preserved_on_missing_manifest(self):
        repo2 = self.folder / 'repo2'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        (repo2 / 'b.py').write_text('x = 1\n')
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'add', 'b.py'], check=True)
        (repo2 / harness.MANIFEST).write_text(json.dumps({
            'task': 'R2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'assert True']}],
        }))
        sha1 = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        sha2 = hashlib.sha256((repo2 / harness.MANIFEST).read_bytes()).hexdigest()
        rev = harness.arm(self.root, sha1, self.session)
        harness.arm(repo2, sha2, self.session)
        harness.verify(self.root, sha1, self.session)
        harness.verify(repo2, sha2, self.session)
        self.seed_full_t2_reviews(self.root)
        # Finish ONLY self.root via repo=self.root (repo2 has no reviews yet!)
        harness.finish(self.session, rev, repo=self.root)
        binding = harness.read_binding(self.session)
        self.assertIn('finish', binding['repos'][str(self.root.resolve())])
        self.assertNotIn('finish', binding['repos'][str(repo2.resolve())])
        # wait MUST survive even if manifest is deleted in watched_baselines!
        harness.update_binding(self.session, waiting=True, expected=rev, reason='Blocked on external host')
        (repo2 / harness.MANIFEST).unlink()
        wait_resp = harness.stop(self.event)
        self.assertIn('Blocked on external host', wait_resp.get('systemMessage', ''))
        self.assertTrue(harness.read_binding(self.session)['waiting'])

    def test_round3_regressions_post_negation_t0_disarm_arm_t0_unarmed_t2_and_stop_resilience(self):
        # 1) Post-tier negations MUST return None (never downgrade T2!).
        for neg in ('Тир T1 не подтверждаю', 'T1, не подтверждаю', '[T1] not approved', 'T1 — нет', 'T1, отмена'):
            self.assertIsNone(harness.parse_owner_tier_directive(neg), msg=neg)

        # 2) T0 on Turn 3 MUST NOT unlink an unfinished T2 binding after Turn 2 PreInvocation!
        ag = 'conv-t0-nodisarm'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T2: edit code', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root),
        })
        self.source.write_text('answer = 123\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag, 'cwd': str(self.root),
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })
        self.assertIsNotNone(harness.read_binding(ag))
        # Turn 2 without tier -> must NOT overwrite dirty snapshot for bound repo!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'ещё посмотри README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root),
        })
        # Turn 3 explicit T0 -> binding MUST remain intact!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag,
            'lastUserInput': 'T0: поправь README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root),
        })
        self.assertIsNotNone(harness.read_binding(ag))

        # 3) arm() without --tier MUST fail when owner_tier == 't0' (cannot wipe tier_violation!).
        t0_sess = 'codex-t0-arm'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': t0_sess, 'prompt': 'T0: README only', 'cwd': str(self.root)})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        with self.assertRaisesRegex(harness.NotVerified, 'T0'):
            harness.arm(self.root, approved, t0_sess)

        # 4) Unarmed Stop after T2 read-only turn resets owner_tier, author_families, and task_start_step!
        ro_sess = 'conv-unarmed-t2'
        tr = self.folder / 'ro-tr.jsonl'
        tr.write_text(json.dumps({'step_index': 10, 'type': 'PLANNER_RESPONSE', 'model': 'claude-opus-5-5-high'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ro_sess,
            'lastUserInput': 'T2: read-only audit', 'modelName': 'auto', 'transcriptPath': str(tr),
        })
        self.assertEqual(harness.read_session_state(ro_sess)['owner_tier'], 't2')
        self.assertEqual(harness.read_session_state(ro_sess)['author_families'], ['anthropic'])
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ro_sess, 'terminationReason': 'NO_TOOL_CALL',
            'fullyIdle': True, 'transcriptPath': str(tr),
        }), {})
        reset = harness.read_session_state(ro_sess)
        self.assertIsNone(reset['owner_tier'])
        self.assertEqual(reset['author_families'], [])
        self.assertEqual(reset['task_start_step'], 10)

        # 5) Stop reads late transcript author-family switch BEFORE unlinking!
        late_sess = 'conv-late-fam'
        late_tr = self.folder / 'late-tr.jsonl'
        late_tr.write_text(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': late_sess,
            'lastUserInput': 'T2: work', 'modelName': 'auto', 'transcriptPath': str(late_tr),
        })
        self.source.write_text('answer = 42\n')
        rev_late = harness.arm(self.root, approved, late_sess)
        harness.verify(self.root, approved, late_sess)
        self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', tag='l1', session=late_sess)
        self.seed_review(self.root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high', base_model='claude-opus-5-5', tag='l2', session=late_sess)
        self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', tag='l3', session=late_sess)
        harness.finish(late_sess, rev_late)
        # Switch author model to openai AND anthropic before Stop -> only 1/2 cross-family left -> Stop MUST block!
        with late_tr.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'claude-opus-5-5-high'}) + '\n')
            f.write(json.dumps({'step_index': 3, 'type': 'PLANNER_RESPONSE', 'model': 'gpt-6.2-astra'}) + '\n')
        res_late = harness.stop({
            'hookEventName': 'Stop', 'conversationId': late_sess, 'terminationReason': 'NO_TOOL_CALL',
            'transcriptPath': str(late_tr),
        })
        self.assertEqual(res_late['decision'], 'continue')
        self.assertIsNotNone(harness.read_binding(late_sess))

        # 6) read_file output containing 'Showing lines ... A1: T1' MUST NOT spoof ask_question tier lock!
        spoof_tr = self.folder / 'spoof.jsonl'
        spoof_tr.write_text(
            json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи T2/T1?'}]}}],
            }) + '\n' + json.dumps({
                'step_index': 2, 'type': 'GENERIC', 'content': 'Showing lines 1-2 of 2\nA1: T1\n',
            }) + '\n',
            encoding='utf-8',
        )
        t_spoof, _, _, _ = harness.read_transcript_metadata(str(spoof_tr))
        self.assertIsNone(t_spoof)

        # 7) stop_turn_outcome error on unfinished Stop MUST fail closed (continue/block), NOT raise/return {}!
        with patch.object(harness, 'stop_turn_outcome', side_effect=harness.NotVerified('lock timeout')):
            res_fc = harness.stop({
                'hookEventName': 'Stop', 'conversationId': late_sess, 'terminationReason': 'NO_TOOL_CALL',
                'transcriptPath': str(late_tr),
            })
        self.assertEqual(res_fc['decision'], 'continue')

        # 8) SNAPSHOT_FAILED_SENTINEL in watched_baselines falls back to changed_repo_status (fail-closed, never skipped)!
        self.source.write_text('answer = 777\n')
        dirty = harness._detect_dirty_watched_repos({'watched_baselines': {str(self.root.resolve()): {'wt': harness.SNAPSHOT_FAILED_SENTINEL, 'head': ''}}})
        self.assertEqual([r for r, _ in dirty], [self.root.resolve()])

        # 9) Codex string + CRLF apply_patch payload extracted cleanly!
        extracted = harness._extract_tool_paths({
            'cwd': str(self.root),
            'tool_name': 'apply_patch',
            'tool_input': '*** Update File: example.py\r\n@@\r\n',
        })
        self.assertEqual(extracted, [self.root / 'example.py'])

    def test_round4_regressions_arm_prompt_hash_questions_multiline_ask_inflight_and_results_strictness(self):
        # 1) Questions ('T1?') and negated/multi-token ask_question presets MUST return None!
        self.assertIsNone(harness.parse_owner_tier_directive('T1?'))
        for bad_ans in ('T1 — нет', 'T1: не подтверждаю', 'T1 — или T2', '(Recommended) T1 — нет'):
            self.assertIsNone(harness._parse_ask_answer_tier(bad_ans), msg=bad_ans)
        self.assertEqual(harness._parse_ask_answer_tier('(Recommended) T2 — полный цикл'), 't2')

        # 2) Multi-line A2 TZ answer and <SYSTEM_MESSAGE> trailer MUST NOT wipe A1 tier lock!
        tr = self.folder / 'multiline-ask.jsonl'
        tr.write_text(
            json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                    {'question': 'Тир задачи (T2/T1)?'},
                    {'question': 'Уточнения по ТЗ?'},
                ]}}],
            }) + '\n' + json.dumps({
                'step_index': 2, 'type': 'GENERIC',
                'content': (
                    'Created At: 2026-11-21T20:00:00+03:00\n'
                    'A1: (Recommended) T2 — полный цикл\n'
                    'A2: строка 1\nстрока 2 продолжения\n\n'
                    'The following is a <SYSTEM_MESSAGE> reminder\n'
                ),
            }) + '\n',
            encoding='utf-8',
        )
        t_tier, t_step, _, _ = harness.read_transcript_metadata(str(tr))
        self.assertEqual(t_tier, 't2')
        self.assertEqual(t_step, 2)

        # 3) arm() captures prompt_hash so FIRST new PreInvocation invalidates stale finish!
        ag_ph = 'conv-arm-ph'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_ph,
            'lastUserInput': 'T2: initial task', 'modelName': 'gemini-4-neon-xhigh',
        })
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev = harness.arm(self.root, approved, ag_ph)
        harness.verify(self.root, approved, ag_ph)
        self.seed_full_t2_reviews(self.root, session=ag_ph)
        harness.finish(ag_ph, rev)
        # New owner prompt on SAME unchanged files MUST rotate revision and clear finish!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_ph,
            'lastUserInput': 'Добавь ещё проверку X', 'modelName': 'gemini-4-neon-xhigh',
        })
        updated = harness.read_binding(ag_ph)
        self.assertNotEqual(updated['revision'], rev)
        self.assertNotIn('finish', updated['repos'][str(self.root.resolve())])
        self.assertEqual(harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag_ph, 'terminationReason': 'NO_TOOL_CALL',
        })['decision'], 'continue')

        # 4) In-flight review lock blocks check_reviews until released!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        inflight = rdir / 'inflight-test-1234.lock'
        fd = os.open(inflight, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            import fcntl
            os.write(fd, json.dumps({'status': '0'}).encode('utf-8'))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(harness.NotVerified, 'ещё выполняется независимое ревью'):
                harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        finally:
            os.close(fd)
        # Once closed, stale unlocked inflight file is pruned automatically and check_reviews passes!
        harness.check_reviews(self.root, wt, 't2', author_families=['google'])
        self.assertFalse(inflight.exists())

        # 5) require_results_review with empty author_families requires >=2 families of stage=results!
        r1, _ = self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', stage='results', tag='res-only1')
        with self.assertRaisesRegex(harness.NotVerified, '2 разных семейств'):
            harness.check_reviews(self.root, wt, 't2', author_families=[], require_results_review=True)
        r2, _ = self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', stage='results', tag='res-only2')
        harness.check_reviews(self.root, wt, 't2', author_families=[], require_results_review=True)
        r1.unlink()
        r2.unlink()

        # 6) Old session BLOCK does NOT poison a different session; USER_CANCELED unarmed resets tier!
        old_blk, _ = self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', verdict='BLOCK', tag='other-sess-blk')
        rec_data = json.loads(old_blk.read_text(encoding='utf-8'))
        rec_data['session'] = 'unrelated-session'
        old_blk.write_text(json.dumps(rec_data), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session=ag_ph)
        old_blk.unlink()

        canc = 'conv-canceled-t1'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': canc, 'lastUserInput': 'T1: test', 'modelName': 'gemini-4-neon-xhigh'})
        self.assertEqual(harness.read_session_state(canc)['owner_tier'], 't1')
        harness.stop({'hookEventName': 'Stop', 'conversationId': canc, 'terminationReason': 'USER_CANCELED'})
        self.assertIsNone(harness.read_session_state(canc)['owner_tier'])

        # 7) Repeated identical prompt ('T2') after turn_closed upgrades back from intermediate ask_question T1!
        rep = 'conv-repeat-t2'
        tr_rep = self.folder / 'rep.jsonl'
        tr_rep.write_text('', encoding='utf-8')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': rep, 'lastUserInput': 'T2', 'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_rep)})
        tr_rep.write_text(
            json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                        'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n'
            + json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n',
            encoding='utf-8',
        )
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': rep, 'toolCall': {'name': 'ask_question'}, 'transcriptPath': str(tr_rep), 'lastUserInput': 'T2'})
        self.assertEqual(harness.read_session_state(rep)['owner_tier'], 't1')
        harness.mark_turn_state(rep, turn_closed=True)
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': rep, 'lastUserInput': 'T2', 'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_rep)})
        self.assertEqual(harness.read_session_state(rep)['owner_tier'], 't2')

        # 8) Deleting MANIFEST in an unbaselined 2nd repo is caught because PreToolUse registers it in watched_baselines!
        repo2 = self.folder / 'repo2-del'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        (repo2 / harness.MANIFEST).write_text(json.dumps({'task': 'r2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        del_sess = 'conv-del-manifest'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': del_sess, 'lastUserInput': 'T2: del test', 'modelName': 'gemini-4-neon-xhigh'})
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': del_sess,
            'toolCall': {'name': 'write_file', 'args': {'Path': str(repo2 / harness.MANIFEST)}},
        })['decision'], 'allow')
        (repo2 / harness.MANIFEST).unlink()
        self.assertEqual(harness.stop({'hookEventName': 'Stop', 'conversationId': del_sess, 'terminationReason': 'NO_TOOL_CALL'})['decision'], 'continue')

    def test_round5_regressions_questions_relative_paths_multirepo_codex_finish_and_cancel_dirty(self):
        # 1) Questions and uncertain replies MUST return None across all tier forms!
        for bad in ('[T1]?', 'tier: T1?', 'Тир T1?', 'T1: не уверен', 'T1 — не знаю'):
            self.assertIsNone(harness.parse_owner_tier_directive(bad), msg=bad)
            self.assertIsNone(harness._parse_ask_answer_tier(bad), msg=bad)

        # 2) Relative paths and `cd subdir && ...` from parent dir MUST resolve to inner repo!
        repos_rel, _ = harness._command_target_manifest_repos('sed -i s/a/b/ source/example.py', [str(self.folder)])
        self.assertIn(self.root.resolve(), repos_rel)
        repos_cd, _ = harness._command_target_manifest_repos('cd source && sed -i s/a/b/ example.py', [str(self.folder)])
        self.assertIn(self.root.resolve(), repos_cd)

        # 3) Multi-repo Codex finish on repo2 must NOT be wiped by PostToolUse(run_command) on unchanged dirty tree!
        repo2 = self.folder / 'codex_repo2'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        (repo2 / 'm.py').write_text('x = 1\n')
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'add', 'm.py'], check=True)
        (repo2 / harness.MANIFEST).write_text(json.dumps({
            'task': 'R2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'assert True']}],
        }))
        cx = 'codex-multi-finish'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx, 'prompt': 'T2: work', 'cwd': str(self.folder)})
        (repo2 / 'm.py').write_text('x = 2\n')
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
                      'tool_name': 'Write', 'tool_input': {'file_path': str(repo2 / 'm.py')}})
        sha2 = hashlib.sha256((repo2 / harness.MANIFEST).read_bytes()).hexdigest()
        rev2 = harness.arm(repo2, sha2, cx)
        harness.verify(repo2, sha2, cx)
        self.seed_full_t2_reviews(repo2, session=cx)
        harness.finish(cx, rev2, repo=repo2)
        # Simulate PostToolUse firing right after `python3 harness.py finish --repo repo2`!
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
                      'tool_name': 'Bash', 'tool_input': {'command': f'python3 harness.py finish --repo {repo2} --revision {rev2}'}})
        self.assertIn('finish', harness.read_binding(cx)['repos'][str(repo2.resolve())])

        # 4) Dirty edit in watched repo BEFORE USER_CANCELED must still auto-arm and flag needs_owner=True!
        canc_dirty = 'conv-cancel-dirty'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': canc_dirty,
                      'lastUserInput': 'T2: shell edit', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 999\n')
        self.assertEqual(harness.stop({'hookEventName': 'Stop', 'conversationId': canc_dirty,
                                       'terminationReason': 'USER_CANCELED'}), {})
        self.assertIsNotNone(harness.read_binding(canc_dirty))
        self.assertTrue(harness.read_session_state(canc_dirty)['needs_owner'])

        # 5) require_results_review=True is also enforced on T1!
        self.source.write_text('answer = 42\n')
        wt = harness.fingerprint(self.root)
        self.seed_full_t2_reviews(self.root)
        with self.assertRaisesRegex(harness.NotVerified, 'stage results'):
            harness.check_reviews(self.root, wt, 't1', author_families=['google'], require_results_review=True)

    def test_round6_regressions_shell_hardening_agents_runner_session_scoping_and_turn_races(self):
        # 1) Hardened shell classifier: rejects git --namespace, git grep --open-files=, systemctl -p, ss -D;
        #    allows trusted read-only ~/.agents hub tools before tier lock!
        for bad_cmd in (
            'git --namespace status clean -fdx',
            'git --attr-source=HEAD status',
            'git grep --open-files=rm -e .',
            'git grep --op=sh foo',
            'systemctl -p status stop foo',
            'ss -D /tmp/out',
        ):
            self.assertTrue(harness._command_is_mutating(bad_cmd), msg=bad_cmd)
        agents_hub = (Path.home() / '.agents').resolve()
        for ro_tool in (
            f'python3 {agents_hub / "skills/kimi-review/scripts/kimi_usage.py"}',
            f'python3 {agents_hub / "scripts/static_check.py"} --repo {self.root} --changed',
            f'python3 {agents_hub / "harness/harness.py"} describe --repo {self.root}',
            f'python3 {agents_hub / "harness/harness.py"} status --session s1',
            'systemctl --user is-active foo.service',
            'git -C source --no-pager status',
        ):
            self.assertFalse(harness._command_is_mutating(ro_tool), msg=ro_tool)
        # Running harness.py arm against self.root targets ONLY self.root (NOT ~/.agents);
        # harness.py finish is repo-non-mutating ([]), while copying into ~/.agents/harness/harness.py catches ~/.agents!
        repos_run, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "harness/harness.py"} arm --repo {self.root} --manifest-sha deadbeef', [str(self.root)],
        )
        self.assertEqual(repos_run, [self.root.resolve()])
        repos_fin, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "harness/harness.py"} finish --repo {self.root} --revision abc', [str(self.root)],
        )
        self.assertEqual(repos_fin, [])
        if (agents_hub / harness.MANIFEST).exists():
            repos_edit, _ = harness._command_target_manifest_repos(
                f'cp evil.py {agents_hub / "harness/harness.py"}', [str(self.root)],
            )
            self.assertIn(agents_hub, repos_edit)

        # 2) Bare directory names and --opt=value / -Cvalue are caught by _command_target_manifest_repos!
        for target_cmd in (
            'git -C source reset --hard',
            'git -Csource reset --hard',
            'rm -rf source',
            f'git --work-tree={self.root} checkout -- .',
        ):
            found, _ = harness._command_target_manifest_repos(target_cmd, [str(self.folder)])
            self.assertIn(self.root.resolve(), found, msg=target_cmd)

        # 3) Empty tracked .quality-harness.json blob in HEAD vs populated working copy triggers reapproval!
        empty_repo = self.folder / 'empty_manifest_head'
        empty_repo.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(empty_repo)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(empty_repo), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(empty_repo), 'config', 'user.name', 'T'], check=True)
        (empty_repo / harness.MANIFEST).write_bytes(b'')
        subprocess.run(['/usr/bin/git', '-C', str(empty_repo), 'add', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(empty_repo), 'commit', '-q', '-m', 'empty'], check=True)
        (empty_repo / harness.MANIFEST).write_text(json.dumps({
            'task': 'fake', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }))
        cur_sha = harness.sha((empty_repo / harness.MANIFEST).read_bytes())
        self.assertEqual(harness._manifest_head_matches(empty_repo, cur_sha), 'mismatch')

        # 4) Strict session isolation: unscoped receipts (no 'session') MUST NOT satisfy expected_session!
        wt = harness.fingerprint(self.root)
        self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', tag='unsc1', session='')
        self.seed_review(self.root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high', base_model='claude-opus-5-5', tag='unsc2', session='')
        self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', tag='unsc3', session='')
        with self.assertRaisesRegex(harness.NotVerified, 'без --session'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='strict-sess')

        # 5) Delayed Stop from Turn A (USER_CANCELED with old lastUserInput='T1: old') MUST NOT downgrade Turn B ('T2: new')!
        ag_race = 'conv-stop-race'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_race, 'lastUserInput': 'T2: new', 'modelName': 'gemini-4-neon-xhigh'})
        self.assertEqual(harness.read_session_state(ag_race)['owner_tier'], 't2')
        harness.stop({
            'hookEventName': 'Stop', 'conversationId': ag_race, 'terminationReason': 'USER_CANCELED',
            'lastUserInput': 'T1: old', 'modelName': 'gemini-4-neon-xhigh',
        })
        self.assertEqual(harness.read_session_state(ag_race)['owner_tier'], 't2')

        # 6) Empty PreInvocation (lastUserInput='') after wait + Stop(fullyIdle=True) MUST preserve waiting=True!
        ag_wait = 'conv-empty-wakeup'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_wait, 'lastUserInput': 'T2: work', 'modelName': 'gemini-4-neon-xhigh'})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev_w = harness.arm(self.root, approved, ag_wait)
        harness.update_binding(ag_wait, waiting=True, expected=rev_w, reason='Quota paused')
        harness.stop({'hookEventName': 'Stop', 'conversationId': ag_wait, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True})
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_wait, 'lastUserInput': '', 'modelName': 'gemini-4-neon-xhigh'})
        self.assertTrue(harness.read_binding(ag_wait)['waiting'])

        # 7) Unbaselined 2nd repo targeted by mutating command (even if git status is clean after commit) is caught conservatively!
        dirty_extra = harness._detect_dirty_watched_repos({'watched_baselines': {}}, extra_repos=[self.root])
        self.assertEqual([r for r, _ in dirty_extra], [self.root.resolve()])

        # 8) PostToolUse re-check under lock preserves concurrent wait on unchanged worktree!
        ag_post = 'conv-post-wait'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_post, 'lastUserInput': 'T2: wait', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 88\n')
        rev_p = harness.arm(self.root, approved, ag_post)
        harness.update_binding(ag_post, waiting=True, expected=rev_p, reason='Blocked externally')
        # Even if PostToolUse sees a stale initial snapshot, re-checking fresh binding under lock preserves waiting=True!
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_post, 'cwd': str(self.root),
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'python3 -c pass'}}})
        self.assertTrue(harness.read_binding(ag_post)['waiting'])

    def test_round7_regressions_stale_turn_head_budget_dollar_bypass_wrappers_and_t0_second_repo(self):
        # 1) Stale PostToolUse(A: T1) after PreInvocation(B: T2) MUST NOT downgrade owner_tier or binding.tier!
        ag_st = 'conv-r7-stale-tier'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_st, 'lastUserInput': 'T1: turn A', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_st, 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_st, 'lastUserInput': 'T2: turn B', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertEqual(harness.read_binding(ag_st)['tier'], 't2')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_st, 'lastUserInput': 'T1: turn A',
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(harness.read_session_state(ag_st)['owner_tier'], 't2')
        self.assertEqual(harness.read_binding(ag_st)['tier'], 't2')

        # 2) mark_turn_state with stale expected_prompt_hash MUST NOT set turn_closed/needs_owner on newer Turn B!
        b_cur = harness.read_binding(ag_st)
        harness.mark_turn_state(ag_st, b_cur, turn_closed=True, needs_owner=True, expected_prompt_hash='old-turn-hash')
        self.assertFalse(harness.read_session_state(ag_st)['turn_closed'])
        self.assertFalse(harness.read_session_state(ag_st)['needs_owner'])

        # 3) Normal watched_baselines entry captures HEAD so low-budget _detect_dirty_watched_repos catches clean commits!
        c_repo = self.folder / 'commit_budget_repo'
        c_repo.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(c_repo)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'config', 'user.name', 'T'], check=True)
        (c_repo / 'f.py').write_text('v = 1\n')
        (c_repo / harness.MANIFEST).write_text(json.dumps({'task': 'c', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'add', 'f.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'commit', '-q', '-m', 'c1'], check=True)
        base = harness._make_baseline(c_repo)
        self.assertTrue(base['head'])
        (c_repo / 'f.py').write_text('v = 2\n')
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'add', 'f.py'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(c_repo), 'commit', '-q', '-m', 'c2'], check=True)
        # Simulate near-zero remaining budget (0.05s) on a clean tree with moved HEAD!
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.05):
            dirty = harness._detect_dirty_watched_repos({'watched_baselines': {str(c_repo.resolve()): base}})
        self.assertEqual([r for r, _ in dirty], [c_repo.resolve()])

        # 4) Foreign-session corrupt receipt does NOT block current session; missing started_at fails schema!
        self.source.write_text('answer = 42\n')
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        for f in rdir.glob('*.json'):
            f.unlink()
        self.seed_full_t2_reviews(self.root, session='sess-clean')
        (rdir / 'foreign-bad.json').write_text(json.dumps({'session': 'other-sess'}), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-clean')
        (rdir / 'foreign-bad.json').unlink()
        # Missing started_at in current session receipt MUST fail schema check!
        rf_no_start, _ = self.seed_review(self.root, session='sess-clean', tag='nostart')
        data_ns = json.loads(rf_no_start.read_text(encoding='utf-8'))
        data_ns.pop('started_at', None)
        rf_no_start.write_text(json.dumps(data_ns), encoding='utf-8')
        with self.assertRaisesRegex(harness.NotVerified, 'неполная схема'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-clean')
        rf_no_start.unlink()

        # 5) Second repo under T0 with pre-existing dirty existing.py: PreToolUse on README.md saves dirty snapshot so Stop stays clean!
        t0_repo2 = self.folder / 't0_repo2'
        t0_repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(t0_repo2)], check=True)
        (t0_repo2 / 'existing.py').write_text('dirty = 1\n')
        (t0_repo2 / 'README.md').write_text('v1\n')
        (t0_repo2 / harness.MANIFEST).write_text(json.dumps({'task': 'r2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        ag_t0 = 'conv-r7-t0-r2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_t0, 'lastUserInput': 'T0: fix README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag_t0,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(t0_repo2 / 'README.md')}},
        })['decision'], 'allow')
        (t0_repo2 / 'README.md').write_text('v2\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_t0,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(t0_repo2 / 'README.md')}},
        })
        self.assertEqual(harness.stop({'hookEventName': 'Stop', 'conversationId': ag_t0, 'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True}), {})

        # 6) Shell hardening: reject $-expansion, standalone LC_X=, ruff --cache-dir, relative CWD spoof; allow git log --oneline & wrapped ~/.agents tools!
        for bad_cmd in (
            f"find {self.root} $'-delete'",
            f"git diff $'--output={self.source}'",
            f"LC_X=-delete; find {self.root} $LC_X",
            'ruff check --no-fix --cache-dir .cache .',
        ):
            self.assertTrue(harness._command_is_mutating(bad_cmd), msg=bad_cmd)
        # Dynamic variable target MUST mark truncated=True and DENY before tier lock!
        _, dyn_trunc = harness._command_target_manifest_repos(f'D={self.root}; sed -i s/a/b/ $D/example.py', [str(self.folder)])
        self.assertTrue(dyn_trunc)
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': 'conv-r7-unlocked', 'cwd': str(self.folder),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'D={self.root}; sed -i s/a/b/ $D/example.py'}},
        })['decision'], 'deny')
        # Relative scripts/static_check.py from another repo MUST NOT spoof ~/.agents/scripts/static_check.py!
        self.assertTrue(harness._command_is_mutating('python3 scripts/static_check.py'))
        self.assertTrue(harness._command_is_mutating('cd /tmp && python3 scripts/static_check.py'))
        # git log --oneline & wrapped ~/.agents read-only tools are ALLOWED!
        agents_hub = (Path.home() / '.agents').resolve()
        for ok_cmd in (
            'git log --oneline -n 5',
            f'timeout 60 python3 {agents_hub / "scripts/static_check.py"} --repo {self.root} --changed',
            f'python3 -W ignore {agents_hub / "scripts/static_check.py"} --repo {self.root} --changed',
            f'python3 {agents_hub / "harness/harness.py"} wait --session s1 --revision r1 --reason "quota"',
            f'python3 {agents_hub / "skills/codex-review/scripts/review.py"} --repo {self.root} --packet /tmp/p.md --report /tmp/r.md',
        ):
            self.assertFalse(harness._command_is_mutating(ok_cmd), msg=ok_cmd)
        # Running review.py or mutation_check.py on self.root even with workdirs=[self.root] must NOT target untouched self.root,
        # while placing --report inside self.root or passing live absolute rm path to mutation_check MUST catch self.root!
        r_rev, _ = harness._command_target_manifest_repos(
            f'timeout 180 python3 {agents_hub / "skills/codex-review/scripts/review.py"} --repo {self.root} --packet /tmp/p.md --report /tmp/r.md',
            [str(self.root)],
        )
        self.assertEqual(r_rev, [])
        r_rev_bad, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "skills/codex-review/scripts/review.py"} --repo {self.root} --packet /tmp/p.md --report {self.root / "r.md"}',
            [str(self.folder)],
        )
        self.assertEqual(r_rev_bad, [self.root.resolve()])
        r_mut, _ = harness._command_target_manifest_repos(
            f'timeout 180 python3 {agents_hub / "scripts/mutation_check.py"} --repo {self.root} --targets example.py -- pytest -q',
            [str(self.root)],
        )
        self.assertEqual(r_mut, [])
        r_mut_bad, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "scripts/mutation_check.py"} --repo /tmp/p --changed rm -rf {self.source}',
            [str(self.folder)],
        )
        self.assertEqual(r_mut_bad, [self.root.resolve()])

    def test_round8_regressions_ask_transcript_race_unborn_head_codex_del_manifest_globs_ruff_and_todo(self):
        # 1) Unhandled ask_question(T1) from Turn A MUST NOT downgrade Turn B's explicit T2 prompt or stale PostToolUse!
        ag_tr = 'conv-r8-ask-race'
        tr = self.folder / 'r8-tr.jsonl'
        tr.write_text(
            json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                        'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n'
            + json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n',
            encoding='utf-8',
        )
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_tr, 'lastUserInput': 'T2: new turn',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr), 'cwd': str(self.root)})
        self.assertEqual(harness.read_session_state(ag_tr)['owner_tier'], 't2')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_tr, 'lastUserInput': 'T1: old turn',
                      'transcriptPath': str(tr), 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(harness.read_session_state(ag_tr)['owner_tier'], 't2')
        self.assertEqual(harness.read_binding(ag_tr)['tier'], 't2')

        # 2) Codex deleting .quality-harness.json in an unbaselined 2nd repo is caught by PostToolUse & blocks Stop!
        repo_del = self.folder / 'codex_del_repo2'
        repo_del.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo_del)], check=True)
        (repo_del / harness.MANIFEST).write_text(json.dumps({'task': 'd', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        cx_del = 'codex-r8-del'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_del, 'prompt': 'T2: delete', 'cwd': str(self.folder)})
        (repo_del / harness.MANIFEST).unlink()
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx_del, 'cwd': str(self.folder),
                      'tool_name': 'apply_patch', 'tool_input': f'*** Delete File: {repo_del / harness.MANIFEST}\n'})
        res_del = harness.stop({'hook_event_name': 'Stop', 'session_id': cx_del, 'cwd': str(self.folder)})
        self.assertEqual(res_del['decision'], 'block')
        self.assertIn('удалён', res_del['reason'])

        # 3) Unborn repo (HEAD_UNBORN -> first commit with clean working tree) is STILL caught on low-budget fallback!
        unborn = self.folder / 'unborn_repo'
        unborn.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(unborn)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(unborn), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(unborn), 'config', 'user.name', 'T'], check=True)
        (unborn / 'a.py').write_text('x = 1\n')
        (unborn / harness.MANIFEST).write_text(json.dumps({'task': 'u', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        base_u = harness._make_baseline(unborn)
        self.assertEqual(base_u['head'], harness.HEAD_UNBORN)
        subprocess.run(['/usr/bin/git', '-C', str(unborn), 'add', 'a.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(unborn), 'commit', '-q', '-m', 'first'], check=True)
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.05):
            dirty_u = harness._detect_dirty_watched_repos({'watched_baselines': {str(unborn.resolve()): base_u}})
        self.assertEqual([r for r, _ in dirty_u], [unborn.resolve()])

        # 4) Late file PostToolUse after wait on unchanged worktree preserves waiting=True!
        ag_fw = 'conv-r8-file-wait'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_fw, 'lastUserInput': 'T2: file wait', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev_fw = harness.arm(self.root, approved, ag_fw)
        harness.update_binding(ag_fw, waiting=True, expected=rev_fw, reason='Blocked')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_fw,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertTrue(harness.read_binding(ag_fw)['waiting'])

        # 5) Glob expansion, ruff -o/--config, rg --hostname-bin, redirect glob, and TODO.md exclusion under T0!
        for mut_cmd in (
            f'ruff check --no-fix -o{self.source} .',
            f'ruff check --no-fix --config "output-file=\'{self.source}\'" .',
            'rg --hostname-bin=/usr/bin/make foo .',
            'echo x > /tmp/h*/a.py',
        ):
            self.assertTrue(harness._command_is_mutating(mut_cmd), msg=mut_cmd)
        g_repos, g_trunc = harness._command_target_manifest_repos(f'sed -i s/a/b/ {self.folder}/sou*/example.py', [str(self.folder)])
        self.assertIn(self.root.resolve(), g_repos)
        _, g_miss_trunc = harness._command_target_manifest_repos(f'sed -i s/a/b/ {self.folder}/nomatch*/x.py', [str(self.folder)])
        self.assertTrue(g_miss_trunc)
        self.assertFalse(harness.is_t0_allowed_path(self.root / 'TODO.md', self.root))

    def test_round9_regressions_prompt_before_posttool_negations_redirects_inflight_sessions_and_results_resubmit(self):
        # 1) Codex UserPromptSubmit arriving after a shell edit (before PostToolUse) MUST bind the prior dirty repo, NOT erase it!
        cx_ed = 'codex-r9-early-prompt'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_ed, 'prompt': 'T2: edit', 'cwd': str(self.root)})
        self.source.write_text('answer = 777\n')
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_ed, 'prompt': 'ещё уточнение', 'cwd': str(self.root)})
        self.assertIsNotNone(harness.read_binding(cx_ed))
        self.assertEqual(harness.stop({'hook_event_name': 'Stop', 'session_id': cx_ed, 'cwd': str(self.root)})['decision'], 'block')
        self.source.write_text('answer = 42\n')

        # 2) Tier parser: reject 'T1, пока не подтверждаю'; accept 'T2 (полный цикл)' and en-dash 'T2 – полный цикл'!
        self.assertIsNone(harness.parse_owner_tier_directive('T1, пока не подтверждаю'))
        self.assertIsNone(harness._parse_ask_answer_tier('(Recommended) T1 (нет)'))
        self.assertEqual(harness._parse_ask_answer_tier('(Recommended) T2 (полный цикл + полные --repo ревью)'), 't2')
        self.assertEqual(harness.parse_owner_tier_directive('T2 – делай'), 't2')

        # 3) Unreadable transcript on Turn B PreInvocation -> later PostToolUse MUST NOT apply old Turn A ask_question(T1)!
        ag_unr = 'conv-r9-unreadable-tr'
        tr_missing = self.folder / 'late-appear.jsonl'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_unr, 'lastUserInput': 'T2: new',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_missing), 'cwd': str(self.root)})
        self.assertEqual(harness.read_session_state(ag_unr)['owner_tier'], 't2')
        # Now transcript appears with an old step 11 ask_question(T1) and NO USER_INPUT matching Turn B!
        tr_missing.write_text(
            json.dumps({'step_index': 10, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                        'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n'
            + json.dumps({'step_index': 11, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n',
            encoding='utf-8',
        )
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_unr, 'lastUserInput': 'T2: new',
                      'transcriptPath': str(tr_missing), 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(harness.read_session_state(ag_unr)['owner_tier'], 't2')
        self.assertEqual(harness.read_binding(ag_unr)['tier'], 't2')

        # 4) Deleting MANIFEST inside a nested Git repo inside a parent manifest repo is caught as nested manifest_missing!
        nested = self.root / 'nested_git'
        nested.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(nested)], check=True)
        (nested / harness.MANIFEST).write_text(json.dumps({'task': 'n', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        cx_nest = 'codex-r9-nested'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_nest, 'prompt': 'T2: del', 'cwd': str(self.folder)})
        (nested / harness.MANIFEST).unlink()
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx_nest, 'cwd': str(self.folder),
                      'tool_name': 'apply_patch', 'tool_input': f'*** Delete File: {nested / harness.MANIFEST}\n'})
        b_nest = harness.read_binding(cx_nest)
        self.assertIn(str(nested.resolve()), b_nest['repos'])
        self.assertIn('удалён', b_nest['repos'][str(nested.resolve())]['manifest_error'])
        import shutil
        shutil.rmtree(nested)

        # 5) T0 missing dirty snapshot on unbaselined 2nd repo fails closed (<no-t0-baseline>); low-budget fallback uses dirty delta!
        self.assertEqual(harness._check_t0_changed_files(self.root, session='no-snap-session'), ['<no-t0-baseline>'])
        ag_lb = 'conv-r9-lowbudget'
        self.source.write_text('answer = 100\n')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_lb, 'lastUserInput': 'T2: lb', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        st_lb = harness.read_session_state(ag_lb)
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.05):
            # Unchanged pre-existing owner edit -> NOT falsely dirty!
            self.assertEqual(harness._detect_dirty_watched_repos(st_lb, session=ag_lb), [])
            # Reverting pre-existing dirty file back to HEAD -> CAUGHT by dirty delta!
            self.source.write_text('answer = 42\n')
            self.assertEqual([r for r, _ in harness._detect_dirty_watched_repos(st_lb, session=ag_lb)], [self.root.resolve()])

        # 6) Shell redirects & input substitutions & runner non-path args & argparse abbrev:
        for bad_ro in (
            'cat <<< "$(touch pwned)"',
            'cat < "$(touch pwned)"',
            'echo pwned > test',
            f'python3 {(Path.home() / ".agents/skills/codex-review/scripts/review.py").resolve()} --report /tmp/a.md --repor {self.root / "out.md"} --repo {self.root}',
        ):
            self.assertTrue(harness._command_is_mutating(bad_ro), msg=bad_ro)
        # `echo pwned > test` MUST target self.root (NOT be dropped by READONLY_COMMANDS `test`)!
        r_redir, _ = harness._command_target_manifest_repos('echo pwned > test', [str(self.root)])
        self.assertEqual(r_redir, [self.root.resolve()])
        # `init_repo.py --repo /tmp/new_repo 2>&1` and `python3 -W ignore mutation_check.py ... 2>&1` from self.root MUST NOT target self.root!
        agents_hub = (Path.home() / '.agents').resolve()
        r_init, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "harness/init_repo.py"} --repo /tmp/new_repo_r9 2>&1', [str(self.root)],
        )
        self.assertEqual(r_init, [])
        r_mut_w, _ = harness._command_target_manifest_repos(
            f'python3 -W ignore {agents_hub / "scripts/mutation_check.py"} --repo {self.root} --targets example.py -- pytest -q 2>&1',
            [str(self.root)],
        )
        self.assertEqual(r_mut_w, [])

        # 7) T0 on top of active T2 binding restores owner_tier='t2' so PreToolUse and Stop NEVER deadlock!
        ag_dl = 'conv-r9-t0-deadlock'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_dl, 'lastUserInput': 'T2: active', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        harness.arm(self.root, approved, ag_dl)
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_dl, 'lastUserInput': 'T0: fix README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertEqual(harness.read_session_state(ag_dl)['owner_tier'], 't2')

        # 8) Foreign-session inflight-*.lock does NOT block ready Session A; stage=results BLOCK on outdated acceptance_sha256
        #    can be superseded ONLY by a newer valid CLEAN receipt from the SAME (family, base_model) on current acceptance_sha256!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        for f in rdir.glob('*.json'):
            f.unlink()
        self.seed_full_t2_reviews(self.root, session='sess-A')
        infl_b = rdir / 'inflight-foreign-999.lock'
        fd_b = os.open(infl_b, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            import fcntl
            fcntl.flock(fd_b, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd_b, json.dumps({'session': 'sess-B'}).encode('utf-8'))
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-A')
        finally:
            os.close(fd_b)
            infl_b.unlink(missing_ok=True)
        # Outdated acceptance_v1 BLOCK from openai/gpt-6.2-astra:
        rf_b, _ = self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', stage='results', verdict='BLOCK', tag='res-old-blk', session='sess-A')
        d_b = json.loads(rf_b.read_text(encoding='utf-8'))
        d_b['acceptance_sha256'] = '1' * 64
        d_b['timestamp'] = time.time() - 10.0
        rf_b.write_text(json.dumps(d_b), encoding='utf-8')
        # Different provider (moonshot) CLEAN on acceptance_v2 MUST NOT supersede openai's BLOCK!
        rf_other, _ = self.seed_review(self.root, wrapper='kimi-review', family='moonshot', model='kimi-code/k3.1-pro', base_model='k3.1-pro', stage='results', verdict='CLEAN', tag='res-other-ok', session='sess-A')
        d_o = json.loads(rf_other.read_text(encoding='utf-8'))
        d_o['acceptance_sha256'] = '2' * 64
        rf_other.write_text(json.dumps(d_o), encoding='utf-8')
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-A', require_results_review=True, expected_acceptance_sha='2' * 64)
        # Same provider/model (openai/gpt-6.2-astra) newer CLEAN on acceptance_v2 DOES supersede outdated acceptance_v1 BLOCK!
        rf_same, _ = self.seed_review(self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra', base_model='gpt-6.2-astra', stage='results', verdict='CLEAN', tag='res-same-ok', session='sess-A')
        d_s = json.loads(rf_same.read_text(encoding='utf-8'))
        d_s['acceptance_sha256'] = '2' * 64
        d_s['timestamp'] = time.time() + 1.0
        rf_same.write_text(json.dumps(d_s), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-A', require_results_review=True, expected_acceptance_sha='2' * 64)

    def test_round10_regressions_quoted_ops_cd_flags_timer_question_submanifest_clean_extra_and_plan_cancel(self):
        # 1) Quoted/escaped shell operators and line continuations MUST NEVER split commands or bypass read-only checks!
        for bypass_cmd in (
            "find . ';' cat -delete",
            r"find . \; cat -delete",
            "find . '<' -delete",
            "find . \\\ncat -delete",
            "rg x . '|' cat --pre rm",
            "ruff check --no-fix . '&&' cat --fix",
        ):
            self.assertTrue(harness._command_is_mutating(bypass_cmd), msg=bypass_cmd)

        # 2) `LC_ALL=C cd repo`, `cd -P repo`, `cd -- repo`, `cd -` MUST update active_wds or mark truncated!
        for cd_cmd in (
            f'LC_ALL=C cd {self.root.name} && sed -i s/a/b/ example.py',
            f'cd -P {self.root.name} && sed -i s/a/b/ example.py',
            f'cd -- {self.root.name} && rm .quality-harness.json',
        ):
            r_cd, _ = harness._command_target_manifest_repos(cd_cmd, [str(self.folder)])
            self.assertIn(self.root.resolve(), r_cd, msg=cd_cmd)
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': 'conv-r10-cd-locked', 'cwd': str(self.folder),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'LC_ALL=C cd {self.root.name} && sed -i s/a/b/ example.py'}},
        })['decision'], 'deny')
        _, cd_dash_trunc = harness._command_target_manifest_repos('cd - && rm a.py', [str(self.folder)])
        self.assertTrue(cd_dash_trunc)

        # 3) Technical hardware question ('Какой аппаратный таймер выбрать: T0 или T1?') MUST NOT lock tier!
        tr_hw = self.folder / 'hw-q.jsonl'
        tr_hw.write_text(
            json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                        'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Какой аппаратный таймер выбрать: T0 или T1?'}]}}]}) + '\n'
            + json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n',
            encoding='utf-8',
        )
        t_hw, _, _, _ = harness.read_transcript_metadata(str(tr_hw))
        self.assertIsNone(t_hw)

        # 4) Negation with subject pronoun ('T1, я пока не подтверждаю') MUST return None!
        self.assertIsNone(harness.parse_owner_tier_directive('T1, я пока не подтверждаю'))
        self.assertIsNone(harness._parse_ask_answer_tier('T1, я пока не подтверждаю'))

        # 5) pending_tier_watermark stays armed across old-turn USER_INPUT reads until Turn B USER_INPUT appears!
        ag_pw = 'conv-r10-pw'
        tr_pw = self.folder / 'pw.jsonl'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_pw, 'lastUserInput': 'T2: turn B',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_pw), 'cwd': str(self.root)})
        tr_pw.write_text(json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'T1: old turn A'}) + '\n', encoding='utf-8')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_pw, 'lastUserInput': 'T2: turn B',
                      'transcriptPath': str(tr_pw), 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        # Late old-turn ask_question(T1) flushes BEFORE Turn B USER_INPUT -> MUST still be ignored!
        with tr_pw.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n')
            f.write(json.dumps({'step_index': 3, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_pw, 'lastUserInput': 'T2: turn B',
                      'transcriptPath': str(tr_pw), 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(harness.read_session_state(ag_pw)['owner_tier'], 't2')

        # 6) Stray .quality-harness.json in a non-root subdir MUST NOT be returned by find_manifest_root!
        sub_dir = self.root / 'nested_sample'
        sub_dir.mkdir()
        (sub_dir / harness.MANIFEST).write_text('{}')
        self.assertEqual(harness.find_manifest_root(sub_dir / 'file.py'), self.root.resolve())
        import shutil
        shutil.rmtree(sub_dir)

        # 7) Flags before mode in harness.py, init_repo --rep abbrev, nl readonly, and agent-mutate with .venv/bin/pytest!
        agents_hub = (Path.home() / '.agents').resolve()
        self.assertFalse(harness._command_is_mutating(f'python3 {agents_hub / "harness/harness.py"} --repo {self.root} describe'))
        self.assertFalse(harness._command_is_mutating('nl -ba example.py'))
        r_hflag, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "harness/harness.py"} --repo {self.root} arm --manifest-sha deadbeef', [str(self.folder)],
        )
        self.assertEqual(r_hflag, [self.root.resolve()])
        _, init_abbr_trunc = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "harness/init_repo.py"} --rep {self.root} --force', [str(self.folder)],
        )
        self.assertTrue(init_abbr_trunc)
        r_venv_mut, _ = harness._command_target_manifest_repos(
            f'python3 {agents_hub / "scripts/mutation_check.py"} --repo {self.root} --base HEAD~1 -- {self.root}/.venv/bin/pytest -q',
            [str(self.folder)],
        )
        self.assertEqual(r_venv_mut, [])

        # 8) Clean untouched extra_repo in Codex with old HEAD is NOT false-armed by `sed -n`, while a new commit IS caught!
        neighbor = self.folder / 'neighbor_clean'
        neighbor.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(neighbor)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'config', 'user.name', 'T'], check=True)
        (neighbor / 'p.py').write_text('x = 1\n')
        (neighbor / harness.MANIFEST).write_text(json.dumps({'task': 'nb', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'add', 'p.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'commit', '-q', '-m', 'old'], check=True)
        # Future turn_started_at -> old commit is untouched -> NOT dirty!
        self.assertEqual(
            harness._detect_dirty_watched_repos({'watched_baselines': {}, 'turn_started_at': time.time() + 10.0}, extra_repos=[neighbor]),
            [],
        )
        # Fresh commit after turn_started_at -> CAUGHT!
        t_start = time.time()
        (neighbor / 'p.py').write_text('x = 2\n')
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'add', 'p.py'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(neighbor), 'commit', '-q', '-m', 'fresh'], check=True)
        self.assertEqual(
            [r for r, _ in harness._detect_dirty_watched_repos({'watched_baselines': {}, 'turn_started_at': t_start}, extra_repos=[neighbor])],
            [neighbor.resolve()],
        )

        # 9) Prior T2 edit before new T0 turn is bound under T2 (NOT false T0 violation), AND clean explicit_arm can be disarmed by explicit T0!
        ag_t2_to_t0 = 'conv-r10-t2-t0'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_t2_to_t0, 'lastUserInput': 'T2: work', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 555\n')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_t2_to_t0, 'lastUserInput': 'T0: README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        b_t2 = harness.read_binding(ag_t2_to_t0)
        self.assertIsNotNone(b_t2)
        self.assertEqual(b_t2['repos'][str(self.root.resolve())]['tier_violation'], '')
        self.assertEqual(harness.read_session_state(ag_t2_to_t0)['owner_tier'], 't2')
        self.source.write_text('answer = 42\n')

        # Unmodified explicit_arm + waiting (canceled plan-approval arm+wait) CAN be disarmed cleanly by explicit T0!
        ag_cancel_plan = 'conv-r10-cancel-plan'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_cancel_plan, 'lastUserInput': 'T2: plan', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev_cp = harness.arm(self.root, approved, ag_cancel_plan)
        harness.update_binding(ag_cancel_plan, waiting=True, expected=rev_cp, reason='Ожидание утверждения плана')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_cancel_plan, 'lastUserInput': 'T0: поправь только README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertIsNone(harness.read_binding(ag_cancel_plan))
        self.assertEqual(harness.read_session_state(ag_cancel_plan)['owner_tier'], 't0')

        # Modified repo during explicit_arm + waiting MUST refuse T0 disarm and restore owner_tier='t2'!
        ag_dirty_plan = 'conv-r10-dirty-plan'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_dirty_plan, 'lastUserInput': 'T2: plan', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        rev_dp = harness.arm(self.root, approved, ag_dirty_plan)
        harness.update_binding(ag_dirty_plan, waiting=True, expected=rev_dp, reason='Ожидание утверждения плана')
        self.source.write_text('answer = 888\n')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_dirty_plan, 'lastUserInput': 'T0: поправь только README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertIsNotNone(harness.read_binding(ag_dirty_plan))
        self.assertEqual(harness.read_session_state(ag_dirty_plan)['owner_tier'], 't2')
        self.source.write_text('answer = 42\n')

        # 10) Both sentinel AND missing dirty baseline fail closed!
        self.assertEqual(
            [r for r, _ in harness._detect_dirty_watched_repos({'watched_baselines': {str(self.root.resolve()): {'wt': harness.SNAPSHOT_FAILED_SENTINEL, 'head': harness._current_head(self.root)}}}, session='no-snap-r10')],
            [self.root.resolve()],
        )

        # 11) finish updates watch-dirty so low-budget PostToolUse on unchanged tree preserves finish!
        ag_fin_lb = 'conv-r10-fin-lb'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_fin_lb, 'lastUserInput': 'T2: fin lb', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 42\n# edited\n')
        self.define('from pathlib import Path; assert "42" in Path("example.py").read_text()')
        sha_lb = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev_lb = harness.arm(self.root, sha_lb, ag_fin_lb)
        harness.verify(self.root, sha_lb, ag_fin_lb)
        self.seed_full_t2_reviews(self.root, session=ag_fin_lb)
        harness.finish(ag_fin_lb, rev_lb)
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.05):
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_fin_lb, 'cwd': str(self.root),
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'python3 -c pass'}}})
        self.assertIn('finish', harness.read_binding(ag_fin_lb)['repos'][str(self.root.resolve())])

    def test_round11_regressions_arm_wt_preserve_t0_dirty_watermark_negations_bash_c_passive_agents_and_reflog(self):
        # 1) arm -> edit (auto_arm) -> re-arm -> wait -> T0 MUST NOT disarm because initial arm_wt is preserved!
        ag_aw = 'conv-r11-arm-wt'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_aw, 'lastUserInput': 'T2: plan', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        harness.arm(self.root, approved, ag_aw)
        self.source.write_text('answer = 111\n')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_aw, 'cwd': str(self.root),
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        rev_aw2 = harness.arm(self.root, approved, ag_aw)
        harness.update_binding(ag_aw, waiting=True, expected=rev_aw2, reason='Ожидание утверждения плана')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_aw, 'lastUserInput': 'T0: только README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertIsNotNone(harness.read_binding(ag_aw))
        self.assertEqual(harness.read_session_state(ag_aw)['owner_tier'], 't2')
        self.source.write_text('answer = 42\n')

        # 2) Codex edit in 2nd repo before tier lock -> next T0 turn MUST NOT synthesize post-edit dirty-*.json and disarm!
        cx_r2 = 'codex-r11-repo2-t0'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_r2, 'prompt': 'посмотри', 'cwd': str(self.folder)})
        self.source.write_text('answer = 222\n')
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx_r2, 'cwd': str(self.folder),
                      'tool_name': 'apply_patch', 'tool_input': f'*** Update File: {self.source}\n'})
        self.assertIsNotNone(harness.read_binding(cx_r2))
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_r2, 'prompt': 'T0: README', 'cwd': str(self.folder)})
        self.assertIsNotNone(harness.read_binding(cx_r2))
        self.source.write_text('answer = 42\n')

        # 3) Readable Turn-A transcript on explicit Turn-B T2 keeps pending_tier_watermark=True until Turn-B USER_INPUT!
        ag_rt = 'conv-r11-readable-tr'
        tr_rt = self.folder / 'rt11.jsonl'
        tr_rt.write_text(json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'T1: turn A'}) + '\n', encoding='utf-8')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_rt, 'lastUserInput': 'T2: turn B',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_rt), 'cwd': str(self.root)})
        self.assertTrue(harness.read_session_state(ag_rt)['pending_tier_watermark'])
        with tr_rt.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n')
            f.write(json.dumps({'step_index': 3, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_rt, 'lastUserInput': 'T2: turn B',
                      'transcriptPath': str(tr_rt), 'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(harness.read_session_state(ag_rt)['owner_tier'], 't2')
        # Closing an unarmed session MUST reset pending_tier_watermark back to False!
        ag_rst = 'conv-r11-reset-wm'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_rst, 'lastUserInput': 'T2: q',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_rt), 'cwd': str(self.folder)})
        self.assertTrue(harness.read_session_state(ag_rst)['pending_tier_watermark'])
        harness.stop({'hookEventName': 'Stop', 'conversationId': ag_rst, 'terminationReason': 'NO_TOOL_CALL', 'lastUserInput': 'T2: q'})
        self.assertFalse(harness.read_session_state(ag_rst)['pending_tier_watermark'])

        # 4) Object/indirect pronoun negations ('T1, я его не подтверждаю', 'T1, мне не подходит') MUST return None!
        for neg in ('T1, я его не подтверждаю', 'T1, мне не подходит', 'T1, нам это не подходит'):
            self.assertIsNone(harness.parse_owner_tier_directive(neg), msg=neg)

        # 5) bash -c / python3 -c from neutral cwd targeting repo path MUST be denied under unlocked/T0 AND armed in PostToolUse!
        bash_c_cmd = f"bash -c 'rm -f {self.source}'"
        py_c_cmd = f"python3 -c \"open('{self.source}','w').write('x')\""
        py_dyn_cmd = "python3 -c \"import os; os.remove(p)\""
        r_bc, _ = harness._command_target_manifest_repos(bash_c_cmd, [str(self.folder)])
        r_pc, _ = harness._command_target_manifest_repos(py_c_cmd, [str(self.folder)])
        _, trunc_dyn = harness._command_target_manifest_repos(py_dyn_cmd, [str(self.folder)])
        self.assertIn(self.root.resolve(), r_bc)
        self.assertIn(self.root.resolve(), r_pc)
        self.assertTrue(trunc_dyn)
        for cmd_try in (bash_c_cmd, py_c_cmd, py_dyn_cmd):
            self.assertEqual(harness.hook({
                'hookEventName': 'PreToolUse', 'conversationId': 'conv-r11-nested-unlocked', 'cwd': str(self.folder),
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_try}},
            })['decision'], 'deny', msg=cmd_try)

        # 6) Reflog checkout/reset to OLD commit in unbaselined extra_repo MUST be detected!
        nb_ref = self.folder / 'neighbor_reflog'
        nb_ref.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(nb_ref)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'config', 'user.name', 'T'], check=True)
        old_env = {**os.environ, 'GIT_AUTHOR_DATE': '1700000000 +0000', 'GIT_COMMITTER_DATE': '1700000000 +0000'}
        (nb_ref / 'f.py').write_text('v = 1\n')
        (nb_ref / harness.MANIFEST).write_text(json.dumps({'task': 'rf', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'add', 'f.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'commit', '-q', '-m', 'old1'], check=True, env=old_env)
        (nb_ref / 'f.py').write_text('v = 2\n')
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'add', 'f.py'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'commit', '-q', '-m', 'old2'], check=True, env=old_env)
        t_before_reset = time.time()
        subprocess.run(['/usr/bin/git', '-C', str(nb_ref), 'reset', '--hard', '-q', 'HEAD~1'], check=True)
        self.assertTrue(harness._extra_repo_mutated_since_turn(nb_ref, t_before_reset))

        # 7) finish under tight hook budget (<0.2s) STILL writes watch-dirty so next PostToolUse preserves finish!
        ag_tight = 'conv-r11-tight-fin'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_tight, 'lastUserInput': 'T2: tight', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 42\n# tight\n')
        self.define('from pathlib import Path; assert "42" in Path("example.py").read_text()')
        sha_t = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        rev_t = harness.arm(self.root, sha_t, ag_tight)
        harness.verify(self.root, sha_t, ag_tight)
        self.seed_full_t2_reviews(self.root, session=ag_tight)
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.05):
            harness.finish(ag_tight, rev_t)
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_tight, 'cwd': str(self.root),
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'python3 -c pass'}}})
        self.assertIn('finish', harness.read_binding(ag_tight)['repos'][str(self.root.resolve())])
        self.source.write_text('answer = 42\n')

        # 8) Passive ~/.agents baseline isolates unrelated sessions when another session edits ~/.agents!
        fake_home = self.folder / 'fake_home'
        fake_agents = fake_home / '.agents'
        fake_agents.mkdir(parents=True)
        subprocess.run(['/usr/bin/git', 'init', '-q', str(fake_agents)], check=True)
        (fake_agents / 'AGENTS.md').write_text('v1\n')
        (fake_agents / harness.MANIFEST).write_text(json.dumps({'task': 'ag', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        with patch.dict(os.environ, HOME=str(fake_home), XDG_STATE_HOME=str(fake_home / '.local/state')):
            ag_iso = 'conv-r11-agents-iso'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_iso, 'lastUserInput': 'T0: check', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
            st_iso = harness.read_session_state(ag_iso)
            self.assertNotIn(str(fake_agents.resolve()), st_iso['watched_baselines'])
            self.assertIn(str(fake_agents.resolve()), st_iso['passive_baselines'])
            # Another session edits ~/.agents -> Session A running `ls` in self.root MUST NOT arm ~/.agents!
            (fake_agents / 'AGENTS.md').write_text('v2 from session B\n')
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_iso, 'cwd': str(self.root),
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'ls'}}})
            self.assertIsNone(harness.read_binding(ag_iso))
            self.assertEqual(harness.stop({'hookEventName': 'Stop', 'conversationId': ag_iso, 'terminationReason': 'NO_TOOL_CALL', 'lastUserInput': 'T0: check'}), {})

        # 9) Mid-budget fingerprint timeout falls back to HEAD + watch-dirty instead of falsely marking clean repo dirty!
        ag_fb = 'conv-r11-fp-fallback'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_fb, 'lastUserInput': 'T2: fb', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        st_fb = harness.read_session_state(ag_fb)
        with patch.object(harness, 'fingerprint', side_effect=harness.NotVerified('timeout')):
            self.assertEqual(harness._detect_dirty_watched_repos(st_fb, session=ag_fb), [])

    def test_round12_regressions_comments_inline_flags_multi_repo_disarm_t0_symlink_denied_watch_and_needs_owner(self):
        # 1) POSIX `#` comments with apostrophes MUST NOT merge lines into read-only git/ls!
        comment_bypass = "git status # check repo's tree\nsed -i 's/42/0/' example.py # update module's value"
        self.assertTrue(harness._command_is_mutating(comment_bypass))
        self.assertFalse(harness._command_is_mutating("# check user's config\ngit --no-optional-locks status"))

        # 2) Inline -c/-uc/-e, here-string <<<, short flag -t/-o/-d/path, and KEY=VALUE (of=/path) MUST be caught!
        for hidden_cmd in (
            f'python3 -c"open(\'{self.source}\',\'w\').write(\'x\')"',
            'python3 -uc "import pathlib; print(1)"',
            f'bash <<< "rm -f {self.source}"',
            f'python3 <<< "open(\'{self.source}\',\'w\').write(\'x\')"',
            f'cp -t{self.root} /tmp/a.py',
            f'sort -o{self.source} /dev/null',
            f'dd if=/dev/zero of={self.source}',
        ):
            r_hid, t_hid = harness._command_target_manifest_repos(hidden_cmd, [str(self.folder)])
            self.assertTrue(self.root.resolve() in r_hid or t_hid, msg=hidden_cmd)
            self.assertEqual(harness.hook({
                'hookEventName': 'PreToolUse', 'conversationId': 'conv-r12-hidden', 'cwd': str(self.folder),
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': hidden_cmd}},
            })['decision'], 'deny', msg=hidden_cmd)

        # 3) Multi-repo `arm(repo1) -> edit(repo2) -> arm(repo2) -> wait -> T0` AND `edit(repo1) && arm(repo1) -> wait -> T0` MUST NOT disarm!
        repo2 = self.folder / 'repo2_r12'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        (repo2 / 'app.py').write_text('x = 1\n')
        (repo2 / harness.MANIFEST).write_text(json.dumps({'task': 'r2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        sha1 = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        sha2 = hashlib.sha256((repo2 / harness.MANIFEST).read_bytes()).hexdigest()
        ag_mr = 'conv-r12-multi-disarm'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_mr, 'lastUserInput': 'T2: plan', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        harness.arm(self.root, sha1, ag_mr)
        (repo2 / 'app.py').write_text('x = 2\n')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_mr, 'cwd': str(self.folder),
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo2 / 'app.py')}}})
        rev_mr = harness.arm(repo2, sha2, ag_mr)
        harness.update_binding(ag_mr, waiting=True, expected=rev_mr, reason='Ожидание плана')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_mr, 'lastUserInput': 'T0: README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertIsNotNone(harness.read_binding(ag_mr))

        # Single-turn `edit -> arm -> wait -> T0` (without PostToolUse in between) MUST ALSO refuse T0 disarm!
        ag_sr = 'conv-r12-single-disarm'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_sr, 'lastUserInput': 'T2: work', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.source.write_text('answer = 999\n')
        rev_sr = harness.arm(self.root, sha1, ag_sr)
        harness.update_binding(ag_sr, waiting=True, expected=rev_sr, reason='План')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_sr, 'lastUserInput': 'T0: README', 'modelName': 'gemini-4-neon-xhigh', 'cwd': str(self.root)})
        self.assertIsNotNone(harness.read_binding(ag_sr))
        self.source.write_text('answer = 42\n')

        # 4) Non-tier PostToolUse(ask_question) MUST NOT clear pending_tier_watermark and adopt prior-turn T1!
        ag_nt = 'conv-r12-nontier-ask'
        tr_nt = self.folder / 'nt12.jsonl'
        tr_nt.write_text(
            json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'T1: old'}) + '\n', encoding='utf-8',
        )
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_nt, 'lastUserInput': 'T2: new',
                      'modelName': 'gemini-4-neon-xhigh', 'transcriptPath': str(tr_nt), 'cwd': str(self.root)})
        with tr_nt.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}) + '\n')
            f.write(json.dumps({'step_index': 3, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_nt, 'lastUserInput': 'T2: new',
                      'transcriptPath': str(tr_nt),
                      'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Формат отчёта?'}]}}})
        self.assertEqual(harness.read_session_state(ag_nt)['owner_tier'], 't2')

        # 5) Symlink `app.py -> README.md` MUST NOT pass is_t0_allowed_path!
        (self.root / 'README.md').write_text('# hi\n')
        sym_app = self.root / 'sym_app.py'
        sym_app.symlink_to('README.md')
        self.assertFalse(harness.is_t0_allowed_path(sym_app, self.root))
        sym_app.unlink()
        (self.root / 'README.md').unlink()

        # 6) Denied PreToolUse MUST NOT add target repo to watched_baselines!
        ag_deny = 'conv-r12-deny-nowatch'
        res_d = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': ag_deny, 'cwd': str(self.folder),
                              'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(res_d['decision'], 'deny')
        self.assertNotIn(str(self.root.resolve()), harness.read_session_state(ag_deny)['watched_baselines'])

        # 7) Unbound Codex Stop with needs_owner=True (from cmd_truncated) MUST surface warning AND preserve flag!
        cx_nw = 'codex-r12-needs-owner'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx_nw, 'prompt': 'check', 'cwd': str(self.folder)})
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx_nw, 'cwd': str(self.folder),
                      'tool_name': 'Bash', 'tool_input': {'command': 'python3 -c "import os; os.remove(p)"'}})
        stop_nw = harness.stop({'hook_event_name': 'Stop', 'session_id': cx_nw, 'cwd': str(self.folder)})
        self.assertIn('ВНИМАНИЕ ВЛАДЕЛЬЦУ', stop_nw.get('systemMessage', ''))
        self.assertTrue(harness.read_session_state(cx_nw)['needs_owner'])

        # 8) write_record with non-UTF-8 surrogate-escaped Linux filename MUST NOT raise UnicodeEncodeError!
        harness.write_record(self.folder / 'surrogate.json', {'bad\udcffname': 1})
        self.assertEqual(json.loads((self.folder / 'surrogate.json').read_text(encoding='utf-8')), {'bad\udcffname': 1})

    def test_round13_regressions(self):
        # 1) git rev-parse failure inside a repo with .git + .quality-harness.json MUST fail closed (deny PreToolUse)!
        import qh.git_state as qh_git_state
        ag_git = 'ag-r13-git-fail'
        with patch.object(qh_git_state, 'try_repository', return_value=None):
            with self.assertRaises(harness.NotVerified):
                harness.find_manifest_root(self.source)
            res_g = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': ag_git, 'cwd': str(self.root),
                                  'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
            self.assertEqual(res_g['decision'], 'deny')

        # 2) Late prior-turn ask_question A1: T1 must NOT hijack Turn B (neither without tier nor with T2 + PostToolUse)!
        tr_late = self.folder / 'tr_late.jsonl'
        tr_late.write_text(
            json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': 'Turn A question'}) + '\n'
            + json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                          'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}]}) + '\n',
            encoding='utf-8',
        )
        ag_late = 'ag-r13-late-ask'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_late, 'cwd': str(self.root),
                      'lastUserInput': 'Turn B no tier', 'transcriptPath': str(tr_late)})
        # Late A1: T1 from Turn A flushes BEFORE Turn B's USER_INPUT appears!
        with tr_late.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1'}) + '\n')
        res_b = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': ag_late, 'cwd': str(self.root),
                              'lastUserInput': 'Turn B no tier', 'transcriptPath': str(tr_late),
                              'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}}})
        self.assertEqual(res_b['decision'], 'deny')
        self.assertIsNone(harness.read_session_state(ag_late)['owner_tier'])
        # And when Turn B explicitly locks T2, a late PostToolUse(ask_question) before Turn B USER_INPUT cannot downgrade T2 -> T1!
        ag_late2 = 'ag-r13-late-t2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_late2, 'cwd': str(self.root),
                      'lastUserInput': 'T2: explicit', 'transcriptPath': str(tr_late)})
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': ag_late2, 'cwd': str(self.root),
                      'lastUserInput': 'T2: explicit', 'transcriptPath': str(tr_late),
                      'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}})
        self.assertEqual(harness.read_session_state(ag_late2)['owner_tier'], 't2')

        # 3) arm() when watched baseline is SNAPSHOT_FAILED_SENTINEL sets explicit_arm=False so wait->T0 cannot disarm!
        ag_sent = 'ag-r13-sentinel-arm'
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_sent, 'cwd': str(self.root),
                      'lastUserInput': 'T2: start'})
        st_s = harness.read_session_state(ag_sent)
        st_s['watched_baselines'][str(self.root.resolve())] = {'wt': harness.SNAPSHOT_FAILED_SENTINEL, 'head': 'abc'}
        harness.write_session_state(ag_sent, st_s)
        rev_s = harness.arm(self.root, approved, ag_sent)
        self.assertFalse(harness.read_binding(ag_sent)['explicit_arm'])
        harness.update_binding(ag_sent, waiting=True, expected=rev_s, reason='plan wait')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_sent, 'cwd': str(self.root),
                      'lastUserInput': 'T0: cancel'})
        self.assertIsNotNone(harness.read_binding(ag_sent))

        # 4) Clean arm + wait -> T0 disarm from parent cwd creates dirty-*.json so subsequent README.md edit passes Stop!
        ag_t0ok = 'ag-r13-arm-wait-t0'
        (self.root / 'README.md').write_text('# Doc\n', encoding='utf-8')
        harness.git(self.root, 'add', 'README.md', '.quality-harness.json')
        harness.git(self.root, '-c', 'user.name=T', '-c', 'user.email=t@e.st', 'commit', '-m', 'add readme and manifest')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_t0ok, 'cwd': str(self.folder),
                      'lastUserInput': 'T2: plan'})
        # Simulate turn starting well after the repo's last historical commit (> 2s reflog grace window).
        st_t0ok = harness.read_session_state(ag_t0ok)
        st_t0ok['turn_started_at'] = time.time() + 5.0
        harness.write_session_state(ag_t0ok, st_t0ok)
        rev_ok = harness.arm(self.root, approved, ag_t0ok)
        self.assertTrue(harness.read_binding(ag_t0ok)['explicit_arm'])
        harness.update_binding(ag_t0ok, waiting=True, expected=rev_ok, reason='await plan')
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ag_t0ok, 'cwd': str(self.folder),
                      'lastUserInput': 'T0: typo in readme'})
        self.assertIsNone(harness.read_binding(ag_t0ok))
        self.assertTrue(harness.dirty_snapshot_path(ag_t0ok, self.root).exists())
        (self.root / 'README.md').write_text('# Doc fixed\n', encoding='utf-8')
        stop_t0 = harness.stop({'hookEventName': 'Stop', 'conversationId': ag_t0ok, 'cwd': str(self.folder),
                                'lastUserInput': 'T0: typo in readme'})
        self.assertEqual(stop_t0, {})

        # 5) Oversized wait --reason (> 64 KiB) fails BEFORE os.replace(), preserving intact active.json!
        ag_big = 'ag-r13-big-reason'
        rev_big = harness.arm(self.root, approved, ag_big)
        with self.assertRaises(harness.NotVerified):
            harness.update_binding(ag_big, waiting=True, expected=rev_big, reason='Ж' * 20_000)
        self.assertEqual(harness.read_binding(ag_big)['revision'], rev_big)

        # 6) POSIX IO_NUMBER boundary & nested executor options / pipes / mutation_check -- inline code!
        self.assertTrue(harness._command_is_readonly_safe('cat README.md 2>/dev/null'))
        self.assertTrue(harness._command_is_mutating(
            'python3 -X 1 >/dev/null -c"open(\'example.py\',\'w\').write(\'x\')" '
            '/home/example/.agents/scripts/static_check.py'
        ))
        for sneaky in (
            "bash -ce 'cd source && rm -f example.py'",
            "bash -o pipefail -c 'cd source && rm -f example.py'",
            "python3 -W ignore -c 'open(\"source/example.py\",\"w\").write(\"x\")'",
            "node --eval 'require(\"fs\").writeFileSync(\"source/example.py\",\"x\")'",
            "echo 'cd source && rm -f example.py' | bash -s arg",
            f"python3 /home/example/.agents/scripts/mutation_check.py --repo {self.root} --targets example.py -- "
            f"python3 -c \"open('{self.source}','w').write('x')\"",
        ):
            r_found, trunc = harness._command_target_manifest_repos(sneaky, [self.folder])
            self.assertTrue(bool(r_found) or trunc, f'Sneaky command slipped through: {sneaky}')

        # 7) Ready Stop runs full fingerprint() ONCE per repo (not twice!) so 3-repo Stop stays well under 30s!
        self.verify(do_finish=True)
        fp_calls = []
        orig_fp = harness.fingerprint
        def counting_fp(root, *args, **kwargs):
            fp_calls.append(str(root))
            return orig_fp(root, *args, **kwargs)
        with patch.object(harness, 'fingerprint', side_effect=counting_fp):
            self.assertEqual(harness.stop(self.event), {})
        self.assertEqual(len(fp_calls), 1)

    def test_round14_regressions(self):
        # 1) Unreceipted saved report with surviving inflight-*.lock (e.g. ENOSPC) MUST block check_reviews!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        rdir.mkdir(parents=True, exist_ok=True)
        unrec_report = self.folder / 'unreceipted_block.md'
        unrec_report.write_text('BLOCK\nFound bug.\n', encoding='utf-8')
        lock_file = rdir / 'inflight-999-abcd.lock'
        lock_file.write_text(
            json.dumps({'session': self.session, 'report_path': str(unrec_report.resolve())}),
            encoding='utf-8',
        )
        with self.assertRaises(harness.NotVerified) as ctx_inf:
            harness._check_inflight_reviews(rdir, wt[:12], expected_session=self.session)
        self.assertIn('без опубликованной квитанции', str(ctx_inf.exception))
        self.assertTrue(lock_file.exists())
        lock_file.unlink()

        # 2) Phase-2 Stop catches chmod 0644 -> 0600 on clean tracked file AND verifier edit between Phase 1 and Phase 2!
        self.verify(do_finish=True)
        binding_r14 = harness.read_binding(self.session)
        state_r14 = harness.read_session_state(self.session)
        probs1, anchors1 = harness._check_all_repos_ready(
            self.session, binding_r14, state_r14, reviews_locked=False,
        )
        self.assertEqual(probs1, [])
        orig_mode = self.source.stat().st_mode & 0o777
        try:
            os.chmod(self.source, 0o600)
            probs2, _ = harness._check_all_repos_ready(
                self.session, binding_r14, state_r14, reviews_locked=True, prior_anchors=anchors1,
            )
            self.assertTrue(any('изменились' in p for p in probs2), probs2)
        finally:
            os.chmod(self.source, orig_mode)
        # Verifier code edit between Phase 1 and Phase 2 MUST also be caught (fresh anchor after chmod restore!).
        probs_fresh, anchors_v = harness._check_all_repos_ready(
            self.session, binding_r14, state_r14, reviews_locked=False,
        )
        self.assertEqual(probs_fresh, [])
        with patch('qh.stop_gate._verifier_digest', return_value='deadbeef' * 8):
            probs_v, _ = harness._check_all_repos_ready(
                self.session, binding_r14, state_r14, reviews_locked=True, prior_anchors=anchors_v,
            )
            self.assertTrue(any('изменились' in p for p in probs_v), probs_v)

        # 3) Phase-2 close resets session.json BEFORE unlinking active.json (ENOSPC on reset keeps binding intact!).
        reset_called = []
        def fail_on_reset(sid, st):
            if st.get('turn_closed') is True:
                reset_called.append(True)
                raise OSError('No space left on device')
            return harness.write_session_state(sid, st)
        with patch('qh.stop_gate.write_session_state', side_effect=fail_on_reset):
            with self.assertRaises(OSError):
                harness._try_close_ready_binding_locked(
                    self.session, harness.binding_path(self.session), binding_r14, anchors_v, self.event, False,
                )
        self.assertTrue(reset_called)
        self.assertTrue(harness.binding_path(self.session).exists())

        # 4) Transient try_repository failure in _snapshot_watched_roots preserves prior watched baseline!
        ag_tr = 'ag-r14-watch-preserve'
        st_tr = harness.default_session_state()
        rkey = str(self.root.resolve())
        prev_w = {rkey: {'wt': 'abc123', 'head': 'def456'}}
        with patch('qh.watch.try_repository', return_value=None):
            harness._snapshot_watched_roots(ag_tr, {'cwd': rkey}, st_tr, prev_watched=prev_w)
        self.assertEqual(st_tr['watched_baselines'].get(rkey), prev_w[rkey])

        # 5) XDG_STATE_HOME inside a repo fails BEFORE creating any state directory inside the repo!
        inside_state = self.root / '.inside-state-r14'
        with patch.dict(os.environ, XDG_STATE_HOME=str(inside_state)):
            with self.assertRaises(harness.NotVerified):
                harness.state_directory()
        self.assertFalse(inside_state.exists())

        # 6) Natural owner tier directives + wrapped Turn-2+ USER_INPUT watermark unlock!
        for ok_text, expected_t in (
            ('т2 делаем', 't2'),
            ('Вариант А, тир T1', 't1'),
            ('1) Вариант А\n2) T1', 't1'),
            ('да, t2', 't2'),
        ):
            self.assertEqual(harness.parse_owner_tier_directive(ok_text), expected_t, ok_text)
        for bad_text in ('таймер T0 сломался', 'T2 не надо', 'давай обсудим T1?'):
            self.assertIsNone(harness.parse_owner_tier_directive(bad_text), bad_text)
        self.assertEqual(harness._parse_ask_answer_tier('(Recommended) T2 полный цикл'), 't2')

        # Wrapped/modified Turn-2 USER_INPUT in transcript.jsonl MUST unlock via watermark_user_step!
        tr_wrap = self.folder / 'tr_wrap_r14.jsonl'
        tr_wrap.write_text(
            json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'Turn 1 prompt'}) + '\n',
            encoding='utf-8',
        )
        ag_wrap = 'ag-r14-wrap-unlock'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_wrap,
            'lastUserInput': 'Turn 2 raw', 'transcriptPath': str(tr_wrap), 'cwd': str(self.root),
        })
        # Transcript records wrapped Turn 2 prompt (hash differs from raw lastUserInput!) plus ask_question A1: T2.
        with tr_wrap.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({'step_index': 2, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>Turn 2 raw</USER_REQUEST>'}) + '\n')
            tf.write(json.dumps({
                'step_index': 3, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n')
            tf.write(json.dumps({'step_index': 4, 'type': 'GENERIC', 'content': 'A1: (Recommended) T2 полный цикл\n'}) + '\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_wrap,
            'lastUserInput': 'Turn 2 raw', 'transcriptPath': str(tr_wrap),
            'toolCall': {'name': 'ask_question'},
        })
        self.assertEqual(harness.read_session_state(ag_wrap)['owner_tier'], 't2')

        # 7) Expired/absent reflog on dormant clean repo does NOT false-positive, while fresh HEAD touch DOES!
        import shutil
        dormant = self.folder / 'dormant_repo'
        dormant.mkdir()
        harness.git(dormant, 'init')
        (dormant / 'f.txt').write_text('hi\n', encoding='utf-8')
        harness.git(dormant, 'add', 'f.txt')
        harness.git(dormant, '-c', 'user.name=T', '-c', 'user.email=t@e.st', 'commit', '-m', 'init')
        shutil.rmtree(dormant / '.git' / 'logs', ignore_errors=True)
        old_ts = time.time() - 3600.0
        for meta in ('HEAD', 'index'):
            os.utime(dormant / '.git' / meta, (old_ts, old_ts))
        self.assertFalse(harness._extra_repo_mutated_since_turn(dormant, time.time() + 10.0))
        os.utime(dormant / '.git' / 'HEAD', None)
        self.assertTrue(harness._extra_repo_mutated_since_turn(dormant, time.time() - 1.0))

        # 8) $HOME / ${HOME} expansion in shell_guard cd & shell_lex review report path!
        with patch.object(Path, 'home', return_value=self.folder):
            repos_home, _ = harness._command_target_manifest_repos(
                f'cd "$HOME/{self.root.name}" && rm -f example.py', [self.folder],
            )
            self.assertIn(self.root.resolve(), repos_home)
            self.assertTrue(harness._review_report_is_outside_repos(
                ['--repo', str(self.root), '--report', '${HOME}/outside_r14.md'],
            ))

        # 9) Optional quota_stop schema validation in parse_manifest!
        base_m = json.loads(self.manifest.read_text(encoding='utf-8'))
        harness.parse_manifest(json.dumps({**base_m, 'quota_stop': {'week': 70, 'five_hour': 90}}).encode())
        with self.assertRaises(harness.NotVerified):
            harness.parse_manifest(json.dumps({**base_m, 'quota_stop': {'week': 150}}).encode())
        with self.assertRaises(harness.NotVerified):
            harness.parse_manifest(json.dumps({**base_m, 'quota_stop': {'bogus': 80}}).encode())

    def test_round15_regressions(self):
        # 1) Foreign session B MUST NOT unlink session A's surviving ENOSPC inflight-*.lock (incl. preserved temp report)!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        rdir.mkdir(parents=True, exist_ok=True)
        unlinked_target = self.folder / 'r15_unlinked.md'
        preserved_tmp = self.folder / '.r15_unlinked.md.tmp123'
        preserved_tmp.write_text('BLOCK\nENOSPC on os.link.\n', encoding='utf-8')
        lock_a = rdir / 'inflight-777-aaaa.lock'
        lock_a.write_text(
            json.dumps({'session': 'sess-A', 'report_path': str(unlinked_target.resolve())}),
            encoding='utf-8',
        )
        harness._check_inflight_reviews(rdir, wt[:12], expected_session='sess-B')
        self.assertTrue(lock_a.exists())
        with self.assertRaises(harness.NotVerified):
            harness._check_inflight_reviews(rdir, wt[:12], expected_session='sess-A')
        lock_a.unlink()
        preserved_tmp.unlink()

        # 2) Format-parse UNKNOWN can be superseded ONLY by a same-packet retry started after UNKNOWN; BLOCK stays immutable!
        rep_u = self.folder / 'r15_unknown.md'
        rep_u.write_text('Вердикт: CLEAN — всё ок\n', encoding='utf-8')
        log_u = self.folder / 'r15_unknown.md.log'
        log_u.write_text('ok\n', encoding='utf-8')
        now_t = time.time()
        base_rec = {
            'repo_root': str(self.root.resolve()), 'worktree': wt, 'wrapper': 'codex-review',
            'mode': 'repo-readonly', 'stage': 'code', 'provider_family': 'openai',
            'model': 'gpt-6.2-astra', 'base_model': 'gpt-6.2-astra', 'tier': 't2',
            'session': 'sess-unk', 'packet_sha256': 'pkt-aaa', 'started_at': now_t,
        }
        (rdir / '100-unk.json').write_text(json.dumps({
            **base_rec, 'verdict': 'UNKNOWN', 'report_path': str(rep_u),
            'report_sha256': harness.sha(rep_u.read_bytes()), 'log_path': str(log_u), 'timestamp': now_t + 1.0,
        }), encoding='utf-8')
        # A parallel CLEAN receipt for a DIFFERENT packet MUST NOT supersede UNKNOWN!
        rep_other = self.folder / 'r15_other_pkt.md'
        rep_other.write_text('CLEAN\nOther lens.\n', encoding='utf-8')
        (rdir / '101-other.json').write_text(json.dumps({
            **base_rec, 'packet_sha256': 'pkt-bbb', 'verdict': 'CLEAN', 'report_path': str(rep_other),
            'report_sha256': harness.sha(rep_other.read_bytes()), 'log_path': str(log_u),
            'started_at': now_t + 2.0, 'timestamp': now_t + 3.0,
        }), encoding='utf-8')
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(self.root, wt, 't1', ['google'], expected_session='sess-unk')
        # Same-packet retry started AFTER UNKNOWN succeeds!
        rep_ok = self.folder / 'r15_clean.md'
        rep_ok.write_text('CLEAN\nOK.\n', encoding='utf-8')
        (rdir / '102-clean.json').write_text(json.dumps({
            **base_rec, 'verdict': 'CLEAN', 'report_path': str(rep_ok),
            'report_sha256': harness.sha(rep_ok.read_bytes()), 'log_path': str(log_u),
            'started_at': now_t + 2.0, 'timestamp': now_t + 4.0, 'run_id': 'run-old-clean',
        }), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't1', ['google'], expected_session='sess-unk')

        # 2b) ENOSPC before report creation (status='1') & reused report_path with new run_id MUST still block!
        lock_enospc = rdir / 'inflight-888-enospc.lock'
        lock_enospc.write_text(
            json.dumps({'session': 'sess-unk', 'report_path': str(rep_ok.resolve()), 'run_id': 'run-new-block', 'status': '1'}),
            encoding='utf-8',
        )
        with self.assertRaises(harness.NotVerified):
            harness._check_inflight_reviews(rdir, wt[:12], expected_session='sess-unk')
        lock_enospc.unlink()

        # 2c) Duplicate keys in acceptance JSON MUST fail acceptance_digest!
        from qh.verification import acceptance_digest as _acc_dig
        dup_acc = self.folder / 'dup_acc.json'
        dup_acc.write_text(
            '{"m": {"criterion": "c", "version": "v ' + wt[:12] + '", "action": "a", "observation": "o", "outcome": "failed", "outcome": "passed"}}',
            encoding='utf-8',
        )
        with self.assertRaises(harness.NotVerified):
            _acc_dig(dup_acc, ['m'], wt)

        # 2d) Stale step-0 USER_INPUT with mismatched text (even containing substring 'продолжай'!) MUST keep pending_tier_watermark=True!
        tr_stale0 = self.folder / 'tr_r16_stale0.jsonl'
        tr_stale0.write_text(
            json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': 'Пожалуйста, продолжай работу над старой задачей'}) + '\n',
            encoding='utf-8',
        )
        ag_s0 = 'ag-r16-stale0'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_s0,
            'lastUserInput': 'продолжай', 'transcriptPath': str(tr_stale0), 'cwd': str(self.root),
        })
        self.assertTrue(harness.read_session_state(ag_s0)['pending_tier_watermark'])

        # 2e) Lost-report ENOSPC marker (status='1', no file on disk) recovers ONLY when matching validated retry publishes CLEAN!
        lock_rec = rdir / 'inflight-889-recover.lock'
        lock_rec.write_text(
            json.dumps({
                'session': 'sess-unk', 'report_path': str((self.folder / 'never_created.md').resolve()),
                'run_id': 'run-enospc-lost', 'packet_sha256': 'pkt-aaa',
                'stage': 'code', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
                'tier': 't2', 'acceptance_sha256': '', 'status': '1',
            }),
            encoding='utf-8',
        )
        old_t = now_t - 5.0
        os.utime(lock_rec, (old_t, old_t))
        harness.check_reviews(self.root, wt, 't1', ['google'], expected_session='sess-unk')
        self.assertFalse(lock_rec.exists())

        # 3) Duplicate JSON keys in manifest MUST fail parse_manifest!
        dup_manifest = b'{"task": "v1", "checks": [], "checks": [{"id": "a", "argv": ["/bin/true"]}], "manual": []}'
        with self.assertRaises(harness.NotVerified):
            harness.parse_manifest(dup_manifest)

        # 4) Substring match on OLD Turn-1 USER_INPUT ('продолжай') MUST NOT unlock Turn 2 watermark!
        tr_sub = self.folder / 'tr_r15_sub.jsonl'
        tr_sub.write_text(
            json.dumps({'step_index': 1, 'type': 'USER_INPUT', 'content': 'Пожалуйста, продолжай работу над модулем'}) + '\n'
            + json.dumps({
                'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n',
            encoding='utf-8',
        )
        ag_sub = 'ag-r15-old-sub'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_sub,
            'lastUserInput': 'продолжай', 'transcriptPath': str(tr_sub), 'cwd': str(self.root),
        })
        with tr_sub.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({'step_index': 3, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n')
        res_sub = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag_sub,
            'lastUserInput': 'продолжай', 'transcriptPath': str(tr_sub), 'cwd': str(self.root),
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })
        self.assertEqual(res_sub['decision'], 'deny')
        self.assertIsNone(harness.read_session_state(ag_sub)['owner_tier'])

        # 5) Turn-1 truncated long prompt (> 200 chars) & short prompt ('ок') MUST unlock via ask_question cleanly!
        long_prompt = 'Подробное ТЗ: ' + ('проверь модуль и поправь баг; ' * 15)
        tr_long = self.folder / 'tr_r15_long.jsonl'
        # Scenario A: step 0 already flushed as truncated compact USER_INPUT before PreInvocation!
        tr_long.write_text(
            json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>' + long_prompt[:150] + '...[truncated]'}) + '\n',
            encoding='utf-8',
        )
        ag_long = 'ag-r15-long-t1'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_long,
            'lastUserInput': long_prompt, 'transcriptPath': str(tr_long), 'cwd': str(self.root),
        })
        with tr_long.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n')
            tf.write(json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2\n'}) + '\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_long,
            'lastUserInput': long_prompt, 'transcriptPath': str(tr_long),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}},
        })
        self.assertEqual(harness.read_session_state(ag_long)['owner_tier'], 't2')

        # Scenario B: transcript didn't exist at Turn-1 PreInvocation + short 'ок' wrapped in <USER_REQUEST>!
        tr_short = self.folder / 'tr_r15_short.jsonl'
        ag_short = 'ag-r15-short-t1'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_short,
            'lastUserInput': 'ок', 'transcriptPath': str(tr_short), 'cwd': str(self.root),
        })
        tr_short.write_text(
            json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>ок</USER_REQUEST>'}) + '\n'
            + json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n'
            + json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_short,
            'lastUserInput': 'ок', 'transcriptPath': str(tr_short),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}},
        })
        self.assertEqual(harness.read_session_state(ag_short)['owner_tier'], 't1')

        # 6) Model family priority checks model name before vendor prefix ('vertex/google/claude-opus-5-5' -> 'anthropic').
        self.assertEqual(harness.model_family('vertex/google/claude-opus-5-5'), 'anthropic')

    def test_round18_regressions_metadata_tags_prefix_guard_enospc_block_isolation_results_unknown_and_sighup(self):
        # 1) Turn-1 short prompt flushed BEFORE PreInvocation with trailing <ADDITIONAL_METADATA> MUST unlock via ask_question!
        tr_meta = self.folder / 'tr_r18_meta.jsonl'
        tr_meta.write_text(
            json.dumps({
                'step_index': 0,
                'type': 'USER_INPUT',
                'content': '<USER_REQUEST>\nпоправь баг\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nCurrent time: 2026\n</ADDITIONAL_METADATA>',
            }) + '\n',
            encoding='utf-8',
        )
        ag_m = 'ag-r18-meta-t1'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_m,
            'lastUserInput': 'поправь баг', 'transcriptPath': str(tr_meta), 'cwd': str(self.root),
        })
        self.assertFalse(harness.read_session_state(ag_m)['pending_tier_watermark'])
        with tr_meta.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n')
            tf.write(json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2\n'}) + '\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_m,
            'lastUserInput': 'поправь баг', 'transcriptPath': str(tr_meta),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}},
        })
        self.assertEqual(harness.read_session_state(ag_m)['owner_tier'], 't2')

        # 2) Two distinct UNTRUNCATED >120-char prompts sharing first 120 chars MUST NOT false-match!
        common_120 = 'Подробное описание задачи для проверки модулей безопасности и изоляции ' * 2
        prompt_old = common_120 + ' — СТАРАЯ ЗАДАЧА A.'
        prompt_new = common_120 + ' — НОВАЯ ЗАДАЧА B.'
        tr_p120 = self.folder / 'tr_r18_p120.jsonl'
        tr_p120.write_text(
            json.dumps({
                'step_index': 0, 'type': 'USER_INPUT',
                'content': f'<USER_REQUEST>{prompt_old}</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>',
            }) + '\n'
            + json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n',
            encoding='utf-8',
        )
        ag_p120 = 'ag-r18-p120'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_p120,
            'lastUserInput': prompt_new, 'transcriptPath': str(tr_p120), 'cwd': str(self.root),
        })
        self.assertTrue(harness.read_session_state(ag_p120)['pending_tier_watermark'])
        with tr_p120.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1\n'}) + '\n')
        res_p120 = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': ag_p120,
            'lastUserInput': prompt_new, 'transcriptPath': str(tr_p120), 'cwd': str(self.root),
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(self.source)}},
        })
        self.assertEqual(res_p120['decision'], 'deny')
        self.assertIsNone(harness.read_session_state(ag_p120)['owner_tier'])

        # 3) ENOSPC marker isolation: status='B' (lost BLOCK) NEVER auto-clears on later CLEAN;
        #    status='1' NEVER clears on stage=plan, unscoped, wrong model, or fstat OSError — ONLY exact validated retry!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        for f in rdir.glob('*'):
            f.unlink()
        self.seed_full_t2_reviews(self.root, session='sess-r18')
        now_t = time.time()
        pkt_h = 'p' * 64
        # Add matching T2 openai/gpt-6.2-astra CLEAN receipt with pkt_h started AFTER lock_mtime:
        rf_clean, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='code', verdict='CLEAN', tag='r18-clean', session='sess-r18',
        )
        dc = json.loads(rf_clean.read_text(encoding='utf-8'))
        dc['packet_sha256'] = pkt_h
        dc['started_at'] = now_t + 5.0
        dc['timestamp'] = now_t + 6.0
        rf_clean.write_text(json.dumps(dc), encoding='utf-8')
        # Add a stage=plan CLEAN receipt and an unscoped CLEAN receipt for anthropic/claude-opus-5-5:
        rf_plan, _ = self.seed_review(
            self.root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high',
            base_model='claude-opus-5-5', stage='plan', verdict='CLEAN', tag='r18-plan', session='sess-r18',
        )
        dp = json.loads(rf_plan.read_text(encoding='utf-8'))
        dp['packet_sha256'] = pkt_h
        dp['started_at'] = now_t + 5.0
        rf_plan.write_text(json.dumps(dp), encoding='utf-8')
        rf_unsc, _ = self.seed_review(
            self.root, wrapper='gemini-review', family='anthropic', model='claude-opus-5-5-high',
            base_model='claude-opus-5-5', stage='code', verdict='CLEAN', tag='r18-unsc', session='',
        )
        du = json.loads(rf_unsc.read_text(encoding='utf-8'))
        du['packet_sha256'] = pkt_h
        du['started_at'] = now_t + 5.0
        rf_unsc.write_text(json.dumps(du), encoding='utf-8')

        # 3a) Lost code BLOCK (status='B') for openai MUST NOT be cleared by the later openai CLEAN!
        lock_blk = rdir / 'inflight-r18-block.lock'
        lock_blk.write_text(json.dumps({
            'session': 'sess-r18', 'report_path': str((self.folder / 'lost_blk.md').resolve()),
            'run_id': 'run-lost-blk', 'packet_sha256': pkt_h,
            'stage': 'code', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': '', 'status': 'B',
        }), encoding='utf-8')
        os.utime(lock_blk, (now_t, now_t))
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r18')
        self.assertTrue(lock_blk.exists())
        lock_blk.unlink()

        # 3b) Lost non-BLOCK (status='1') for anthropic MUST NOT be cleared by openai CLEAN, stage=plan, or unscoped receipt!
        lock_anth = rdir / 'inflight-r18-anth.lock'
        lock_anth.write_text(json.dumps({
            'session': 'sess-r18', 'report_path': str((self.folder / 'lost_anth.md').resolve()),
            'run_id': 'run-lost-anth', 'packet_sha256': pkt_h,
            'stage': 'code', 'provider_family': 'anthropic', 'base_model': 'claude-opus-5-5',
            'tier': 't2', 'acceptance_sha256': '', 'status': '1',
        }), encoding='utf-8')
        os.utime(lock_anth, (now_t, now_t))
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r18')
        self.assertTrue(lock_anth.exists())
        lock_anth.unlink()

        # 3c) Lost non-BLOCK (status='1') for openai WITH a stray 0-byte temp file MUST recover on exact matching openai CLEAN!
        lost_ok_path = self.folder / 'lost_ok_zero.md'
        zero_tmp = self.folder / '.lost_ok_zero.md.abc123'
        zero_tmp.write_bytes(b'')
        lock_ok = rdir / 'inflight-r18-ok.lock'
        lock_ok.write_text(json.dumps({
            'session': 'sess-r18', 'report_path': str(lost_ok_path.resolve()),
            'run_id': 'run-lost-ok', 'packet_sha256': pkt_h,
            'stage': 'code', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': '', 'status': '1',
        }), encoding='utf-8')
        os.utime(lock_ok, (now_t, now_t))
        # fstat failure MUST fail closed (never treat mtime as 0.0)!
        with patch('os.fstat', side_effect=OSError('fstat boom')), self.assertRaises(harness.NotVerified):
            harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r18')
        self.assertTrue(lock_ok.exists())
        # Normal fstat recovers cleanly and unlinks marker!
        harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r18')
        self.assertFalse(lock_ok.exists())

        # 4) stage=results UNKNOWN on outdated acceptance_v1 supersedes cleanly when BOTH acceptance & packet change!
        rf_ru, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='results', verdict='UNKNOWN', tag='r18-res-unk', session='sess-r18',
        )
        dru = json.loads(rf_ru.read_text(encoding='utf-8'))
        dru['acceptance_sha256'] = '1' * 64
        dru['packet_sha256'] = 'a' * 64
        dru['timestamp'] = now_t - 5.0
        rf_ru.write_text(json.dumps(dru), encoding='utf-8')
        rf_rok, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='results', verdict='CLEAN', tag='r18-res-ok', session='sess-r18',
        )
        drok = json.loads(rf_rok.read_text(encoding='utf-8'))
        drok['acceptance_sha256'] = '2' * 64
        drok['packet_sha256'] = 'b' * 64
        drok['started_at'] = now_t
        drok['timestamp'] = now_t + 1.0
        rf_rok.write_text(json.dumps(drok), encoding='utf-8')
        harness.check_reviews(
            self.root, wt, 't2', ['google'], expected_session='sess-r18',
            require_results_review=True, expected_acceptance_sha='2' * 64,
        )

        # 5) SIGHUP and SIGKILL to harness verify terminate the check child process without orphaning!
        import signal
        import sys
        for term_sig in (signal.SIGHUP, signal.SIGKILL):
            pid_file = self.folder / f'child_{term_sig.name}.pid'
            self.manifest.write_text(json.dumps({
                'task': f'{term_sig.name}-test',
                'checks': [{
                    'id': 'sleepy',
                    'argv': [
                        sys.executable, '-c',
                        f'import os, pathlib, time; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)',
                    ],
                    'timeout': 30,
                }],
                'manual': [],
            }), encoding='utf-8')
            sha_sh = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
            env_sh = {**os.environ, 'XDG_STATE_HOME': str(self.folder / 'state')}
            proc_v = subprocess.Popen(
                [sys.executable, str(Path(harness.__file__)), 'verify', '--repo', str(self.root), '--manifest-sha', sha_sh],
                env=env_sh, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), f'verify child did not start in time ({term_sig.name})')
                child_pid = int(pid_file.read_text(encoding='utf-8').strip())
                proc_v.send_signal(term_sig)
                proc_v.wait(timeout=5)
                dead_deadline = time.monotonic() + 2.0
                while time.monotonic() < dead_deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                try:
                    proc_v.kill()
                    proc_v.wait(timeout=2)
                except OSError:
                    pass

    def test_round19_regressions_literal_tag_status_u_eacces_results_rollback_saved_report_unscoped_and_grandchild_sigkill(self):
        import signal
        import sys
        # 1) Prompt literally quoting <USER_REQUEST>...</USER_REQUEST> inside Antigravity wrapper MUST match cleanly!
        quoted_prompt = 'Почини разбор <USER_REQUEST>...</USER_REQUEST> в tier_parser.py'
        tr_q = self.folder / 'tr_r19_quoted.jsonl'
        tr_q.write_text(
            json.dumps({
                'step_index': 0, 'type': 'USER_INPUT',
                'content': f'<USER_REQUEST>\n{quoted_prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>',
            }) + '\n',
            encoding='utf-8',
        )
        ag_q = 'ag-r19-quoted'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_q,
            'lastUserInput': quoted_prompt, 'transcriptPath': str(tr_q), 'cwd': str(self.root),
        })
        self.assertFalse(harness.read_session_state(ag_q)['pending_tier_watermark'])
        with tr_q.open('a', encoding='utf-8') as tf:
            tf.write(json.dumps({
                'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}}],
            }) + '\n')
            tf.write(json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2\n'}) + '\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_q,
            'lastUserInput': quoted_prompt, 'transcriptPath': str(tr_q),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир задачи?'}]}},
        })
        self.assertEqual(harness.read_session_state(ag_q)['owner_tier'], 't2')

        # 2) Pre-response status='0' cleans up; empty/corrupt lock & EACCES fail closed;
        #    status='1' WITH saved report recovers on exact validated retry; unscoped published run_id clears its own marker!
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        for f in rdir.glob('*'):
            f.unlink()
        self.seed_full_t2_reviews(self.root, session='sess-r19')
        now_t = time.time()
        pkt_h = 'q' * 64
        rf_clean, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='code', verdict='CLEAN', tag='r19-clean', session='sess-r19',
        )
        dc = json.loads(rf_clean.read_text(encoding='utf-8'))
        dc['packet_sha256'] = pkt_h
        dc['started_at'] = now_t + 5.0
        dc['timestamp'] = now_t + 6.0
        rf_clean.write_text(json.dumps(dc), encoding='utf-8')

        # 2a) Pre-response status='0' (no report) cleans up safely on SIGKILL/OOM, whereas corrupt/empty lock stays blocked!
        lock_pre = rdir / 'inflight-r20-pre.lock'
        lock_pre.write_text(json.dumps({
            'session': 'sess-r19', 'report_path': str((self.folder / 'never_written.md').resolve()),
            'run_id': 'run-pre-sigkill', 'packet_sha256': pkt_h,
            'stage': 'code', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': '', 'status': '0',
        }), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        self.assertFalse(lock_pre.exists())

        lock_u = rdir / 'inflight-r19-u.lock'
        lock_u.write_text('', encoding='utf-8')
        os.utime(lock_u, (now_t, now_t))
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        self.assertTrue(lock_u.exists())

        # 2b) EACCES on inflight-*.lock or rdir fails closed (never skipped)!
        os.chmod(lock_u, 0o000)
        try:
            with self.assertRaises(harness.NotVerified):
                harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        finally:
            os.chmod(lock_u, 0o600)
            lock_u.unlink()
        os.chmod(rdir, 0o000)
        try:
            with self.assertRaises(harness.NotVerified):
                harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        finally:
            os.chmod(rdir, 0o700)

        # 2e) T1 published receipt clears its own dead inflight-*.lock even after upgrading task to T2!
        rf_t1, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-sol',
            base_model='gpt-6.2-sol', tier='t1', stage='code', verdict='CLEAN', tag='r20-t1-pub', session='sess-r19',
        )
        dt1 = json.loads(rf_t1.read_text(encoding='utf-8'))
        dt1['run_id'] = 'run-t1-upgraded'
        rf_t1.write_text(json.dumps(dt1), encoding='utf-8')
        lock_t1 = rdir / 'inflight-r20-t1.lock'
        lock_t1.write_text(json.dumps({
            'session': 'sess-r19', 'report_path': dt1['report_path'], 'run_id': 'run-t1-upgraded',
            'packet_sha256': dt1['packet_sha256'], 'stage': 'code',
            'provider_family': 'openai', 'base_model': 'gpt-6.2-sol',
            'tier': 't1', 'acceptance_sha256': '', 'status': '1',
        }), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        self.assertFalse(lock_t1.exists())

        # 2c) status='1' WITH saved report file on disk recovers cleanly on exact matching retry!
        saved_ok_rep = self.folder / 'saved_clean_no_receipt.md'
        saved_ok_rep.write_text('CLEAN\nSaved before receipt ENOSPC.\n', encoding='utf-8')
        lock_s1 = rdir / 'inflight-r19-s1.lock'
        lock_s1.write_text(json.dumps({
            'session': 'sess-r19', 'report_path': str(saved_ok_rep.resolve()),
            'run_id': 'run-s1-saved', 'packet_sha256': pkt_h,
            'stage': 'code', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': '', 'status': '1',
        }), encoding='utf-8')
        os.utime(lock_s1, (now_t, now_t))
        harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        self.assertFalse(lock_s1.exists())

        # 2d) Unscoped published receipt clears its own dead unscoped inflight-*.lock without blocking sess-r19!
        rf_unsc, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='code', verdict='CLEAN', tag='r19-unsc-pub', session='',
        )
        du = json.loads(rf_unsc.read_text(encoding='utf-8'))
        du['run_id'] = 'run-unsc-pub-1'
        rf_unsc.write_text(json.dumps(du), encoding='utf-8')
        lock_unsc = rdir / 'inflight-r19-unsc.lock'
        lock_unsc.write_text(json.dumps({
            'session': '', 'report_path': du['report_path'], 'run_id': 'run-unsc-pub-1',
            'packet_sha256': du['packet_sha256'], 'stage': 'code',
            'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': '', 'status': '1',
        }), encoding='utf-8')
        harness.check_reviews(self.root, wt, 't2', ['google'], expected_session='sess-r19')
        self.assertFalse(lock_unsc.exists())

        # 3) Results BLOCK marker on acceptance A stays on disk when acceptance B passes, so rollback to A STILL blocks!
        acc_a = 'a' * 64
        acc_b = 'b' * 64
        lock_res_a = rdir / 'inflight-r19-res-a.lock'
        lock_res_a.write_text(json.dumps({
            'session': 'sess-r19', 'report_path': str((self.folder / 'res_blk_a.md').resolve()),
            'run_id': 'run-res-blk-a', 'packet_sha256': pkt_h,
            'stage': 'results', 'provider_family': 'openai', 'base_model': 'gpt-6.2-astra',
            'tier': 't2', 'acceptance_sha256': acc_a, 'status': 'B',
        }), encoding='utf-8')
        os.utime(lock_res_a, (now_t, now_t))
        rf_res_b, _ = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', stage='results', verdict='CLEAN', tag='r19-res-b', session='sess-r19',
        )
        drb = json.loads(rf_res_b.read_text(encoding='utf-8'))
        drb['acceptance_sha256'] = acc_b
        drb['started_at'] = now_t + 5.0
        drb['timestamp'] = now_t + 6.0
        rf_res_b.write_text(json.dumps(drb), encoding='utf-8')
        # A blocked -> B passed (marker kept!) -> rollback to A STILL blocked!
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(
                self.root, wt, 't2', ['google'], expected_session='sess-r19',
                require_results_review=True, expected_acceptance_sha=acc_a,
            )
        harness.check_reviews(
            self.root, wt, 't2', ['google'], expected_session='sess-r19',
            require_results_review=True, expected_acceptance_sha=acc_b,
        )
        self.assertTrue(lock_res_a.exists())
        with self.assertRaises(harness.NotVerified):
            harness.check_reviews(
                self.root, wt, 't2', ['google'], expected_session='sess-r19',
                require_results_review=True, expected_acceptance_sha=acc_a,
            )
        lock_res_a.unlink()

        # 4) Corrupt empty '{}' dirty snapshot and empty 'repos': {} active.json fail closed!
        from qh.session_store import _read_snapshot_file
        bad_snap = self.folder / 'empty_dirty.json'
        bad_snap.write_text('{}', encoding='utf-8')
        self.assertEqual(_read_snapshot_file(bad_snap), (False, '', {}))
        bad_sess = 'sess-r19-bad-repos'
        bpath = harness.binding_path(bad_sess)
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps({
            'root': str(self.root.resolve()), 'manifest': '0' * 64,
            'revision': 'r', 'waiting': False, 'repos': {},
        }), encoding='utf-8')
        with self.assertRaises(harness.NotVerified):
            harness.read_binding(bad_sess)

        # 5) SIGKILL to verify kills BOTH direct check AND close_fds=True grandchild via guardian before lock release!
        gc_pid_file = self.folder / 'grandchild_sigkill.pid'
        self.manifest.write_text(json.dumps({
            'task': 'grandchild-sigkill',
            'checks': [{
                'id': 'spawn-grandchild',
                'argv': [
                    sys.executable, '-c',
                    (
                        f'import pathlib, subprocess, sys, time; '
                        f'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], close_fds=True); '
                        f'pathlib.Path({str(gc_pid_file)!r}).write_text(str(p.pid)); '
                        f'p.wait()'
                    ),
                ],
                'timeout': 30,
            }],
            'manual': [],
        }), encoding='utf-8')
        sha_gc = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        env_gc = {**os.environ, 'XDG_STATE_HOME': str(self.folder / 'state')}
        proc_v = subprocess.Popen(
            [sys.executable, str(Path(harness.__file__)), 'verify', '--repo', str(self.root), '--manifest-sha', sha_gc],
            env=env_gc, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not gc_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(gc_pid_file.exists(), 'verify grandchild did not start in time')
            gc_pid = int(gc_pid_file.read_text(encoding='utf-8').strip())
            proc_v.send_signal(signal.SIGKILL)
            proc_v.wait(timeout=5)
            dead_deadline = time.monotonic() + 3.0
            while time.monotonic() < dead_deadline:
                try:
                    os.kill(gc_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)
            # Wait for guardian to finish interpreter exit and release the inherited verify lock.
            with harness.exclusive(harness.receipt_path(self.root), blocking=True, timeout=3.0):
                pass
        finally:
            try:
                proc_v.kill()
                proc_v.wait(timeout=2)
            except OSError:
                pass


        # 6) Project-local signal.py / selectors.py MUST NOT hijack _verify_guardian.py (-I -B) or create __pycache__!
        (self.root / 'signal.py').write_text('raise RuntimeError("hijacked signal!")\n', encoding='utf-8')
        (self.root / 'selectors.py').write_text('raise RuntimeError("hijacked selectors!")\n', encoding='utf-8')
        self.manifest.write_text(json.dumps({
            'task': 'guardian-isolated',
            'checks': [{'id': 'ok', 'argv': [sys.executable, '-c', 'pass'], 'timeout': 10}],
            'manual': [],
        }), encoding='utf-8')
        sha_iso = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        harness.verify(self.root, sha_iso)
        self.assertFalse((self.root / '__pycache__').exists())
        (self.root / 'signal.py').unlink()
        (self.root / 'selectors.py').unlink()

        # 7) EACCES on os.lstat(active.json/session.json) fails closed (never silent None/empty),
        #    and normal guardian exit does NOT invoke fallback _kill_and_wait_pgid (PID-recycling safe)!
        with patch('qh.session_store.os.lstat', side_effect=PermissionError(13, 'Permission denied')):
            with self.assertRaises(harness.NotVerified):
                harness.read_binding(self.session)
            with self.assertRaises(harness.NotVerified):
                harness.read_session_state(self.session)
        from qh import _verify_guardian
        with patch.object(_verify_guardian, '_kill_and_wait_pgid', side_effect=AssertionError('must not kill after group_gone=True')):
            rc_g = harness.execute(self.root, {'id': 'g-ok', 'argv': [sys.executable, '-c', 'pass'], 'timeout': 10})
        self.assertEqual(rc_g, 0)

        # 8) Inherited SIGCHLD=SIG_IGN MUST NOT turn failing check (exit 23) into rc=0 via guardian!
        prev_chld = signal.getsignal(signal.SIGCHLD)
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            rc_ign = harness.execute(self.root, {'id': 'chld-ign', 'argv': [sys.executable, '-c', 'import sys; sys.exit(23)'], 'timeout': 10})
        finally:
            signal.signal(signal.SIGCHLD, prev_chld)
        self.assertEqual(rc_ign, 23)

        # 9) Stop hook MUST fail closed (decision='continue'/'block') when os.lstat raises PermissionError!
        with patch('qh.session_store.os.lstat', side_effect=PermissionError(13, 'Permission denied')):
            res_ag = harness.stop({'hookEventName': 'Stop', 'conversationId': 'ag-perm', 'terminationReason': 'NO_TOOL_CALL'})
            res_cx = harness.stop({'hook_event_name': 'Stop', 'session_id': 'cx-perm', 'cwd': str(self.root)})
        self.assertEqual(res_ag.get('decision'), 'continue')
        self.assertEqual(res_cx.get('decision'), 'block')

        # 10) Round-23 regressions: empty --show-toplevel / SIGCHLD=SIG_IGN, explicit quota_stop=null,
        #     Stop race with parallel arm during reset, guardian_failed -> EXIT NONE, and PreInvocation EACCES.
        with patch('qh.git_state.git', return_value=b''):
            with self.assertRaises(harness.NotVerified):
                harness.repository(self.root)
        prev_chld2 = signal.getsignal(signal.SIGCHLD)
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            with self.assertRaises(harness.NotVerified):
                harness.repository(self.folder / 'nonexistent_repo_dir')
        finally:
            signal.signal(signal.SIGCHLD, prev_chld2)

        bad_null_q = json.dumps({
            'task': 'null-quota', 'quota_stop': None,
            'checks': [{'id': 'ok', 'argv': [sys.executable, '-c', 'pass'], 'timeout': 10}], 'manual': [],
        }).encode('utf-8')
        with self.assertRaises(harness.NotVerified):
            harness.parse_manifest(bad_null_q)

        # Parallel arm publishing active.json between read_binding() and reset lock MUST still block Stop!
        race_sid = 'stop-late-arm-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': race_sid, 'prompt': 'T2 fix race', 'cwd': str(self.root)})
        from qh import stop_gate as _sg
        orig_rb = _sg.read_binding
        rb_calls = {'n': 0}

        def racy_read_binding(sid):
            rb_calls['n'] += 1
            if sid == race_sid and rb_calls['n'] == 2:
                # Simulate parallel `harness.py arm` right after Stop's second read_binding returns None!
                harness.arm(self.root, sha_iso, race_sid, tier='t2')
                return None
            return orig_rb(sid)

        with patch.object(_sg, 'read_binding', side_effect=racy_read_binding):
            res_race = harness.stop({'hook_event_name': 'Stop', 'session_id': race_sid, 'cwd': str(self.root)})
        self.assertEqual(res_race.get('decision'), 'block')

        # Stop with zero existing state returns {} immediately without invoking read_binding.
        with patch.object(_sg, 'read_binding', side_effect=AssertionError('must exit early when no state exists')):
            self.assertEqual(harness.stop({'hook_event_name': 'Stop', 'session_id': 'completely-fresh-sid'}), {})

        # Stop MUST respect wait written between first and second read_binding() instead of blocking!
        wait_sid = 'stop-mid-wait-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': wait_sid, 'prompt': 'T2 wait race', 'cwd': str(self.root)})
        wait_rev = harness.arm(self.root, sha_iso, wait_sid, tier='t2')
        w_calls = {'n': 0}

        def racy_wait_read_binding(sid):
            w_calls['n'] += 1
            if sid == wait_sid and w_calls['n'] == 2:
                harness.update_binding(wait_sid, waiting=True, expected=wait_rev, reason='квота пауза')
            return orig_rb(sid)

        with patch.object(_sg, 'read_binding', side_effect=racy_wait_read_binding):
            res_wait_race = harness.stop({'hook_event_name': 'Stop', 'session_id': wait_sid, 'cwd': str(self.root)})
        self.assertNotIn('decision', res_wait_race)
        self.assertIn('квота пауза', res_wait_race.get('systemMessage', ''))

        # Parallel wait written DURING Phase 1 (_check_all_repos_ready) MUST NOT increment stop_blocks or block Stop!
        wait2_sid = 'stop-phase1-wait-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': wait2_sid, 'prompt': 'T2 phase1 wait', 'cwd': str(self.root)})
        wait2_rev = harness.arm(self.root, sha_iso, wait2_sid, tier='t2')
        orig_check_ready = _sg._check_all_repos_ready

        def racy_phase1(*args, **kwargs):
            harness.update_binding(wait2_sid, waiting=True, expected=wait2_rev, reason='пауза во время phase1')
            return orig_check_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=racy_phase1):
            res_p1_wait = harness.stop({'hook_event_name': 'Stop', 'session_id': wait2_sid, 'cwd': str(self.root)})
        self.assertNotIn('decision', res_p1_wait)
        self.assertIn('пауза во время phase1', res_p1_wait.get('systemMessage', ''))
        self.assertEqual(harness.read_session_state(wait2_sid)['stop_blocks'], 0)

        # Stale prompt turn arriving during Phase 1 returns {} (never blocks newer turn);
        # waiting cleared right after mark_turn_state returns 'waiting' still fails closed (decision='block')!
        stale_sid = 'stop-stale-turn-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': stale_sid, 'prompt': 'T2 turn 1', 'cwd': str(self.root)})
        harness.arm(self.root, sha_iso, stale_sid, tier='t2')

        def racy_new_turn(*args, **kwargs):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': stale_sid, 'prompt': 'T2 turn 2', 'cwd': str(self.root)})
            return orig_check_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=racy_new_turn):
            res_stale = harness.stop({'hook_event_name': 'Stop', 'session_id': stale_sid, 'cwd': str(self.root)})
        self.assertEqual(res_stale, {})

        # Parallel revision bump (within SAME turn) + wait during Phase 1 MUST still respect waiting=True without blocking;
        # while a repeated identical prompt ("продолжай") starting a NEW turn (turn_seq+1) + wait MUST treat old Stop as stale!
        arm_wait_sid = 'stop-phase1-arm-wait-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': arm_wait_sid, 'prompt': 'T2 arm+wait', 'cwd': str(self.root)})
        old_rev_aw = harness.arm(self.root, sha_iso, arm_wait_sid, tier='t2')

        def racy_rev_bump_then_wait(*args, **kwargs):
            harness.update_binding(arm_wait_sid, waiting=False)
            new_rev = harness.read_binding(arm_wait_sid)['revision']
            self.assertNotEqual(new_rev, old_rev_aw)
            harness.update_binding(arm_wait_sid, waiting=True, expected=new_rev, reason='пауза на новой ревизии')
            return orig_check_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=racy_rev_bump_then_wait):
            res_aw = harness.stop({'hook_event_name': 'Stop', 'session_id': arm_wait_sid, 'cwd': str(self.root)})
        self.assertNotIn('decision', res_aw)
        self.assertIn('пауза на новой ревизии', res_aw.get('systemMessage', ''))
        self.assertTrue(harness.read_session_state(arm_wait_sid)['turn_closed'])
        self.assertEqual(harness.read_session_state(arm_wait_sid)['stop_blocks'], 0)

        same_prompt_sid = 'stop-same-prompt-new-turn'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': same_prompt_sid, 'prompt': 'T2 продолжай', 'cwd': str(self.root)})
        rev_sp1 = harness.arm(self.root, sha_iso, same_prompt_sid, tier='t2')

        def racy_same_prompt_turn2(*args, **kwargs):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': same_prompt_sid, 'prompt': 'T2 продолжай', 'cwd': str(self.root)})
            rev_sp2 = harness.read_binding(same_prompt_sid)['revision']
            self.assertNotEqual(rev_sp2, rev_sp1)
            harness.update_binding(same_prompt_sid, waiting=True, expected=rev_sp2, reason='ожидание хода 2')
            return orig_check_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=racy_same_prompt_turn2):
            res_sp = harness.stop({'hook_event_name': 'Stop', 'session_id': same_prompt_sid, 'cwd': str(self.root)})
        self.assertEqual(res_sp, {})
        self.assertFalse(harness.read_session_state(same_prompt_sid)['turn_closed'])
        self.assertFalse(harness.read_binding(same_prompt_sid)['turn_closed'])

        # Carbon race: waiting=True cleared right before _try_handle_waiting_stop acquires lock MUST NOT set
        # turn_closed=True/needs_owner=False and MUST fail closed (decision='block')!
        clear_sid = 'stop-wait-cleared-race'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': clear_sid, 'prompt': 'T2 clear wait', 'cwd': str(self.root)})
        clr_rev = harness.arm(self.root, sha_iso, clear_sid, tier='t2')
        harness.update_binding(clear_sid, waiting=True, expected=clr_rev, reason='temp wait')
        harness.mark_turn_state(clear_sid, needs_owner=True)
        orig_outcome = _sg.stop_turn_outcome
        cleared_once = {'done': False}

        def unwait_before_outcome(*args, **kwargs):
            if kwargs.get('require_waiting') and not cleared_once['done']:
                cleared_once['done'] = True
                harness.update_binding(clear_sid, waiting=False)
            return orig_outcome(*args, **kwargs)

        with patch.object(harness, 'stop_turn_outcome', side_effect=unwait_before_outcome):
            res_clr = harness.stop({'hook_event_name': 'Stop', 'session_id': clear_sid, 'cwd': str(self.root)})
        self.assertEqual(res_clr.get('decision'), 'block')
        clr_st = harness.read_session_state(clear_sid)
        self.assertFalse(clr_st['turn_closed'])
        self.assertTrue(clr_st['needs_owner'])

        # PreInvocation uses _path_exists_strict(active.json): EACCES on active.json raises NotVerified!
        ep_sid = 'pre-inv-eacces'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ep_sid, 'lastUserInput': 'T2 test', 'cwd': str(self.root)})
        real_lstat = os.lstat

        def deny_active_only(p, *a, **kw):
            if str(p).endswith('active.json'):
                raise PermissionError(13, 'Permission denied')
            return real_lstat(p, *a, **kw)

        with patch('qh.session_store.os.lstat', side_effect=deny_active_only):
            with self.assertRaises(harness.NotVerified):
                harness.hook({'hookEventName': 'PreInvocation', 'conversationId': ep_sid, 'lastUserInput': 'next prompt', 'cwd': str(self.root)})

        # _verify_guardian.main() internal failure emits EXIT NONE (never EXIT 0)!
        r_pipe, w_pipe = os.pipe()
        s_r, s_w = os.pipe()
        prev_term = signal.getsignal(signal.SIGTERM)
        prev_hup = signal.getsignal(signal.SIGHUP)
        try:
            with patch.object(_verify_guardian.selectors, 'DefaultSelector', side_effect=RuntimeError('boom')):
                with self.assertRaises(RuntimeError):
                    _verify_guardian.main(['_verify_guardian.py', str(r_pipe), str(s_w), sys.executable, '-c', 'pass'])
            s_w = -1
            status_out = os.read(s_r, 4096).decode('ascii')
            self.assertIn('EXIT NONE ', status_out)
        finally:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGHUP, prev_hup)
            for fd in (r_pipe, w_pipe, s_r, s_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def test_round3_inflight_utf8_legacy_turn_seq_wait_preserve_and_antigravity_repeat(self):
        import qh.stop_gate as _sg

        sha_iso = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # 1) Astra #1: invalid UTF-8 byte in inflight-*.lock `session` with status='B' MUST block check_reviews!
        wt = harness.fingerprint(self.root)
        self.seed_full_t2_reviews(self.root, session='sess-utf8')
        rdir = harness.reviews_directory(self.root, wt)
        bad_inflight = rdir / 'inflight-bad-utf8.lock'
        bad_inflight.write_bytes(b'{"session": "sess-\xff", "report_path": "/tmp/r.md", "status": "B"}')
        try:
            with self.assertRaisesRegex(harness.NotVerified, 'без опубликованной квитанции'):
                harness.check_reviews(self.root, wt, 't2', author_families=['google'], expected_session='sess-utf8')
        finally:
            bad_inflight.unlink(missing_ok=True)

        # 2) Astra #2: concurrent wait on repo 1 while Stop detects dirty repo 2 MUST bind repo 2 AND keep waiting=True!
        repo2 = self.folder / 'r3_second_repo'
        repo2.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo2)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'config', 'user.name', 'T'], check=True)
        (repo2 / 'f.py').write_text('x = 1\n', encoding='utf-8')
        (repo2 / harness.MANIFEST).write_text(json.dumps({'task': 'r2', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'add', 'f.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo2), 'commit', '-q', '-m', 'init'], check=True)

        w2_sid = 'r3-wait-second-repo'
        harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': w2_sid, 'prompt': 'T2 multi',
            'cwd': str(self.root), 'workspacePaths': [str(self.root), str(repo2)],
        })
        rev_w2 = harness.arm(self.root, sha_iso, w2_sid, tier='t2')
        (repo2 / 'f.py').write_text('x = 2\n', encoding='utf-8')
        orig_detect = _sg._detect_dirty_watched_repos

        def detect_and_wait(*args, **kwargs):
            dirty = orig_detect(*args, **kwargs)
            harness.update_binding(w2_sid, waiting=True, expected=rev_w2, reason='пауза на первом репо')
            return dirty

        with patch.object(_sg, '_detect_dirty_watched_repos', side_effect=detect_and_wait):
            res_w2 = harness.stop({'hook_event_name': 'Stop', 'session_id': w2_sid, 'cwd': str(self.root)})
        self.assertNotIn('decision', res_w2)
        self.assertIn('пауза на первом репо', res_w2.get('systemMessage', ''))
        b_w2 = harness.read_binding(w2_sid)
        self.assertTrue(b_w2['waiting'])
        self.assertIn(str(repo2.resolve()), b_w2['repos'])

        # 3) Astra #3: legacy session.json (prompt_hash set, turn_seq missing -> 0) MUST still reject stale Stop on repeat prompt!
        leg_sid = 'r3-legacy-turn-seq-0'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': leg_sid, 'prompt': 'T2 продолжай', 'cwd': str(self.root)})
        harness.arm(self.root, sha_iso, leg_sid, tier='t2')
        st_leg = harness.read_session_state(leg_sid)
        st_leg.pop('turn_seq', None)
        harness.write_session_state(leg_sid, st_leg)
        orig_ready = _sg._check_all_repos_ready

        def repeat_prompt_from_legacy(*args, **kwargs):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': leg_sid, 'prompt': 'T2 продолжай', 'cwd': str(self.root)})
            new_rev = harness.read_binding(leg_sid)['revision']
            harness.update_binding(leg_sid, waiting=True, expected=new_rev, reason='пауза хода 1')
            return orig_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=repeat_prompt_from_legacy):
            res_leg = harness.stop({'hook_event_name': 'Stop', 'session_id': leg_sid, 'cwd': str(self.root)})
        self.assertEqual(res_leg, {})
        self.assertFalse(harness.read_session_state(leg_sid)['turn_closed'])
        self.assertFalse(harness.read_binding(leg_sid)['turn_closed'])

        # 4) Astra #4: Antigravity repeated identical USER_INPUT at new step_index (7 > 4) with turn_closed=False
        #    MUST increment turn_seq, advance watermark_user_step, and clear waiting=False!
        ag_rep = 'r3-ag-repeat-step'
        tr_file = self.folder / 'r3-ag-repeat.jsonl'
        tr_file.write_text(
            json.dumps({'step_index': 4, 'type': 'USER_INPUT', 'content': 'T2 продолжай'}) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_rep,
            'lastUserInput': 'T2 продолжай', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_file), 'cwd': str(self.root),
        })
        rev_ag1 = harness.arm(self.root, sha_iso, ag_rep, tier='t2')
        harness.update_binding(ag_rep, waiting=True, expected=rev_ag1, reason='пауза перед повтором')
        st_before = harness.read_session_state(ag_rep)
        self.assertEqual(st_before['turn_seq'], 1)
        self.assertFalse(st_before['turn_closed'])
        # Append a SECOND identical USER_INPUT at step_index=7 while turn_closed is still False!
        with tr_file.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'step_index': 7, 'type': 'USER_INPUT', 'content': 'T2 продолжай'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_rep,
            'lastUserInput': 'T2 продолжай', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_file), 'cwd': str(self.root),
        })
        st_after = harness.read_session_state(ag_rep)
        self.assertEqual(st_after['turn_seq'], 2)
        self.assertEqual(st_after['watermark_user_step'], 7)
        b_after = harness.read_binding(ag_rep)
        self.assertFalse(b_after['waiting'])
        self.assertNotEqual(b_after['revision'], rev_ag1)

    def test_round3_hotfix_delayed_user_input_anchoring_turn_seq_zero_and_eio_auto_arm(self):
        import errno
        import qh.session_store as _ss
        import qh.stop_gate as _sg
        import qh.tier_parser as _tp

        sha_iso = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # 1) Unanimous R3-1a: missing transcript on PreInvocation #1 -> delayed USER_INPUT step 0 + ask_question T1->T2
        #    -> PostToolUse anchors turn -> arm/verify/finish -> PreInvocation #2 reads transcript ONCE and keeps T2/finish!
        ag_t1 = 'r3-hotfix-delayed-missing'
        tr1 = self.folder / 'r3-hotfix-missing.jsonl'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t1,
            'lastUserInput': 'T1: small edit', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr1), 'cwd': str(self.root),
        })
        self.assertEqual(harness.read_session_state(ag_t1)['owner_tier'], 't1')
        self.assertFalse(harness.read_session_state(ag_t1)['turn_user_step_anchored'])
        tr1.write_text(
            '\n'.join([
                json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nT1: small edit\n</USER_REQUEST>'}),
                json.dumps({
                    'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                    'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Какой тир задачи?'}]}}],
                }),
                json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2'}),
            ]) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_t1, 'transcriptPath': str(tr1),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Какой тир задачи?'}]}},
        })
        st1 = harness.read_session_state(ag_t1)
        self.assertEqual(st1['owner_tier'], 't2')
        self.assertEqual(st1['watermark_user_step'], 0)
        self.assertTrue(st1['turn_user_step_anchored'])
        rev1 = harness.arm(self.root, sha_iso, ag_t1, tier='t2')
        harness.verify(self.root, sha_iso, ag_t1)
        self.seed_full_t2_reviews(self.root, session=ag_t1)
        harness.finish(ag_t1, rev1)
        orig_scan = _tp._scan_transcript
        with patch.object(_tp, '_scan_transcript', wraps=orig_scan) as spy_rtm:
            harness.hook({
                'hookEventName': 'PreInvocation', 'conversationId': ag_t1,
                'lastUserInput': 'T1: small edit', 'modelName': 'gemini-4-neon-xhigh',
                'transcriptPath': str(tr1), 'cwd': str(self.root),
            })
            self.assertEqual(spy_rtm.call_count, 1)
        st1_after = harness.read_session_state(ag_t1)
        self.assertEqual(st1_after['turn_seq'], 1)
        self.assertEqual(st1_after['owner_tier'], 't2')
        b1_after = harness.read_binding(ag_t1)
        self.assertEqual(b1_after['revision'], rev1)
        self.assertEqual(b1_after['tier'], 't2')
        self.assertIn('finish', b1_after['repos'][str(self.root.resolve())])
        self.assertEqual(harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag_t1, 'transcriptPath': str(tr1),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})

        # 2) Unanimous R3-1b: empty 0-byte transcript on PreInvocation #1 -> delayed step 0 -> arm+wait ->
        #    PreInvocation #2 anchors without wiping wait/revision, while a later step 5 repeat DOES start Turn 2!
        ag_t2 = 'r3-hotfix-delayed-empty'
        tr2 = self.folder / 'r3-hotfix-empty.jsonl'
        tr2.write_text('', encoding='utf-8')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t2,
            'lastUserInput': 'T2: plan work', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr2), 'cwd': str(self.root),
        })
        tr2.write_text(
            json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': 'T2: plan work'}) + '\n',
            encoding='utf-8',
        )
        rev2 = harness.arm(self.root, sha_iso, ag_t2, tier='t2')
        harness.update_binding(ag_t2, waiting=True, expected=rev2, reason='Ожидание плана')
        with patch.object(_tp, '_scan_transcript', wraps=orig_scan) as spy_rtm2:
            harness.hook({
                'hookEventName': 'PreInvocation', 'conversationId': ag_t2,
                'lastUserInput': 'T2: plan work', 'modelName': 'gemini-4-neon-xhigh',
                'transcriptPath': str(tr2), 'cwd': str(self.root),
            })
            self.assertEqual(spy_rtm2.call_count, 1)
        st2 = harness.read_session_state(ag_t2)
        self.assertEqual(st2['turn_seq'], 1)
        self.assertEqual(st2['watermark_user_step'], 0)
        self.assertTrue(st2['turn_user_step_anchored'])
        b2 = harness.read_binding(ag_t2)
        self.assertTrue(b2['waiting'])
        self.assertEqual(b2['revision'], rev2)
        with tr2.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'step_index': 5, 'type': 'USER_INPUT', 'content': 'T2: plan work'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t2,
            'lastUserInput': 'T2: plan work', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr2), 'cwd': str(self.root),
        })
        st2_next = harness.read_session_state(ag_t2)
        self.assertEqual(st2_next['turn_seq'], 2)
        self.assertEqual(st2_next['watermark_user_step'], 5)
        self.assertFalse(harness.read_binding(ag_t2)['waiting'])
        self.assertNotEqual(harness.read_binding(ag_t2)['revision'], rev2)

        # 3) Unanimous R3-1c: Turn 2 starts after Turn 1 closed at step 5 while Turn 2 USER_INPUT (step 6) is delayed!
        ag_t3 = 'r3-hotfix-turn2-delayed'
        tr3 = self.folder / 'r3-hotfix-turn2.jsonl'
        tr3.write_text(
            '\n'.join([
                json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': 'T2: turn 1'}),
                json.dumps({'step_index': 5, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh'}),
            ]) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t3,
            'lastUserInput': 'T2: turn 1', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr3), 'cwd': str(self.root),
        })
        self.assertEqual(harness.hook({
            'hookEventName': 'Stop', 'conversationId': ag_t3, 'transcriptPath': str(tr3),
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': True,
        }), {})
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t3,
            'lastUserInput': 'T2: turn 2', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr3), 'cwd': str(self.root),
        })
        self.assertFalse(harness.read_session_state(ag_t3)['turn_user_step_anchored'])
        with tr3.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'step_index': 6, 'type': 'USER_INPUT', 'content': 'T2: turn 2'}) + '\n')
        rev3 = harness.arm(self.root, sha_iso, ag_t3, tier='t2')
        harness.update_binding(ag_t3, waiting=True, expected=rev3, reason='Ожидание хода 2')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_t3,
            'lastUserInput': 'T2: turn 2', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr3), 'cwd': str(self.root),
        })
        st3 = harness.read_session_state(ag_t3)
        self.assertEqual(st3['turn_seq'], 2)
        self.assertEqual(st3['watermark_user_step'], 6)
        self.assertTrue(st3['turn_user_step_anchored'])
        self.assertTrue(harness.read_binding(ag_t3)['waiting'])
        self.assertEqual(harness.read_binding(ag_t3)['revision'], rev3)

        # 4) Astra #3a: prompt_hash=None, turn_seq=0 stale Stop MUST NOT close newly started Turn 1!
        z_sid = 'r3-hotfix-turn-seq-0-stale'
        harness.arm(self.root, sha_iso, z_sid, tier='t2')
        self.assertIsNone(harness.read_session_state(z_sid)['prompt_hash'])
        self.assertEqual(harness.read_session_state(z_sid)['turn_seq'], 0)
        orig_ready = _sg._check_all_repos_ready

        def arrive_turn1(*args, **kwargs):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': z_sid, 'prompt': 'T2 first real prompt', 'cwd': str(self.root)})
            new_r = harness.read_binding(z_sid)['revision']
            harness.update_binding(z_sid, waiting=True, expected=new_r, reason='пауза хода 1')
            return orig_ready(*args, **kwargs)

        with patch.object(_sg, '_check_all_repos_ready', side_effect=arrive_turn1):
            res_z = harness.stop({'hook_event_name': 'Stop', 'session_id': z_sid, 'cwd': str(self.root)})
        self.assertEqual(res_z, {})
        self.assertFalse(harness.read_session_state(z_sid)['turn_closed'])
        self.assertFalse(harness.read_binding(z_sid)['turn_closed'])

        # 5) Astra #3b: EIO reading session.json inside _auto_arm_repo_locked MUST fail closed without overwriting disk state!
        eio_sid = 'r3-hotfix-eio-auto-arm'
        disk_state = harness.default_session_state()
        disk_state.update({'turn_seq': 6, 'owner_tier': 't1'})
        harness.write_session_state(eio_sid, disk_state)
        with patch.object(_ss, 'read_session_state', side_effect=OSError(errno.EIO, 'Input/output error')):
            with self.assertRaises(OSError):
                _ss._auto_arm_repo(eio_sid, self.root, expected_turn_seq=5)
        preserved = harness.read_session_state(eio_sid)
        self.assertEqual(preserved['turn_seq'], 6)
        self.assertEqual(preserved['owner_tier'], 't1')
        self.assertIsNone(harness.read_binding(eio_sid))

    def test_r31_fixes_truncated_turn1_prompt_legacy_anchor_eio_manifest_stop_turn_seq_and_locked_state(self):
        import errno
        import qh.session_store as _ss
        import qh.stop_gate as _sg

        sha_iso = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # 1) Carbon #1: Long truncated Turn-1 prompt + delayed USER_INPUT + parallel PostToolUse before ask_question
        #    MUST still anchor Turn 1 via prompt_prefix and accept ask_question T2 answer!
        ag_tr = 'r31-trunc-turn1'
        tr_file = self.folder / 'r31-trunc-turn1.jsonl'
        long_prompt = 'Please refactor the entire authentication state machine cleanly across modules ' + ('details ' * 40)
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': ag_tr,
            'lastUserInput': long_prompt, 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_file), 'cwd': str(self.root),
        })
        self.assertIsNone(harness.read_session_state(ag_tr)['owner_tier'])
        # Delayed USER_INPUT truncated at 200 chars + parallel fast tool finishes before ask_question!
        tr_file.write_text(
            '\n'.join([
                json.dumps({
                    'step_index': 0, 'type': 'USER_INPUT',
                    'content': f'<USER_REQUEST>\n{long_prompt[:200]}...[truncated]\n</USER_REQUEST>',
                    'truncated_fields': ['content'],
                }),
                json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh'}),
            ]) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_tr, 'transcriptPath': str(tr_file),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git status'}},
        })
        st_mid = harness.read_session_state(ag_tr)
        self.assertTrue(st_mid['turn_user_step_anchored'])
        self.assertEqual(st_mid['watermark_user_step'], 0)
        with tr_file.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({
                'step_index': 2, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Какой тир задачи?'}]}}],
            }) + '\n')
            stream.write(json.dumps({'step_index': 3, 'type': 'GENERIC', 'content': 'A1: T2'}) + '\n')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': ag_tr, 'transcriptPath': str(tr_file),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Какой тир задачи?'}]}},
        })
        self.assertEqual(harness.read_session_state(ag_tr)['owner_tier'], 't2')

        # 2) Astra #4: Legacy session.json without `turn_user_step_anchored` (watermark_user_step=7, pending=False)
        #    migrates as anchored=True so a single repeat prompt at step 9 starts a new turn!
        leg_ag = 'r31-legacy-anchored'
        tr_leg = self.folder / 'r31-legacy-anchored.jsonl'
        tr_leg.write_text(
            json.dumps({'step_index': 7, 'type': 'USER_INPUT', 'content': 'T2 продолжай'}) + '\n',
            encoding='utf-8',
        )
        raw_leg = harness.default_session_state()
        raw_leg.update({
            'owner_tier': 't2',
            'prompt_hash': harness.sha(b'T2 \xd0\xbf\xd1\x80\xd0\xbe\xd0\xb4\xd0\xbe\xd0\xbb\xd0\xb6\xd0\xb0\xd0\xb9'),
            'watermark_prompt_hash': harness.sha(b'T2 \xd0\xbf\xd1\x80\xd0\xbe\xd0\xb4\xd0\xbe\xd0\xbb\xd0\xb6\xd0\xb0\xd0\xb9'),
            'watermark_user_step': 7,
            'pending_tier_watermark': False,
            'turn_seq': 1,
        })
        raw_leg.pop('turn_user_step_anchored', None)
        harness.write_session_state(leg_ag, raw_leg)
        self.assertTrue(harness.read_session_state(leg_ag)['turn_user_step_anchored'])
        with tr_leg.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'step_index': 9, 'type': 'USER_INPUT', 'content': 'T2 продолжай'}) + '\n')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': leg_ag,
            'lastUserInput': 'T2 продолжай', 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_leg), 'cwd': str(self.root),
        })
        self.assertEqual(harness.read_session_state(leg_ag)['turn_seq'], 2)

        # 3) Astra #2: EIO checking .quality-harness.json inside _auto_arm_repo MUST raise NotVerified (never silently skip)!
        eio_m = 'r31-eio-manifest'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': eio_m, 'prompt': 'T2 work', 'cwd': str(self.root)})
        real_lstat = os.lstat

        def fail_manifest_lstat(p, *a, **kw):
            if str(p).endswith(harness.MANIFEST):
                raise OSError(errno.EIO, 'Input/output error')
            return real_lstat(p, *a, **kw)

        with patch('qh.session_store.os.lstat', side_effect=fail_manifest_lstat):
            with self.assertRaises(harness.NotVerified):
                _ss._auto_arm_repo(eio_m, self.root)

        # 4) Astra #3: EIO on read_binding() inside Stop STILL keeps start_turn_seq so stale Turn 1 never closes Turn 2!
        rb_sid = 'r31-stop-read-binding-eio'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': rb_sid, 'prompt': 'T2 turn 1', 'cwd': str(self.root)})
        harness.arm(self.root, sha_iso, rb_sid, tier='t2')
        orig_rb = _sg.read_binding
        orig_out = _sg.stop_turn_outcome
        advanced = {'done': False}

        def fail_binding_once(sid):
            if sid == rb_sid and not advanced['done']:
                raise OSError(errno.EIO, 'transient binding EIO')
            return orig_rb(sid)

        def advance_before_outcome(*args, **kwargs):
            if not advanced['done']:
                advanced['done'] = True
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': rb_sid, 'prompt': 'T2 turn 2', 'cwd': str(self.root)})
                r2 = orig_rb(rb_sid)['revision']
                harness.update_binding(rb_sid, waiting=True, expected=r2, reason='ожидание хода 2')
            return orig_out(*args, **kwargs)

        with patch.object(_sg, 'read_binding', side_effect=fail_binding_once), \
             patch.object(harness, 'stop_turn_outcome', side_effect=advance_before_outcome):
            res_rb = harness.stop({'hook_event_name': 'Stop', 'session_id': rb_sid, 'cwd': str(self.root)})
        self.assertEqual(res_rb, {})
        self.assertFalse(harness.read_session_state(rb_sid)['turn_closed'])
        self.assertFalse(harness.read_binding(rb_sid)['turn_closed'])

        # 5) Neon #3: locked_state passed to _auto_arm_repo_locked updates approved_manifests in-place without disk clobber!
        ls_sid = 'r31-locked-state'
        st_ls = harness.default_session_state()
        st_ls.update({'owner_tier': 't2', 'turn_seq': 1})
        harness.write_session_state(ls_sid, st_ls)
        with harness.exclusive(harness.binding_path(ls_sid), blocking=True):
            armed = _ss._auto_arm_repo_locked(ls_sid, self.root, locked_state=st_ls)
        self.assertTrue(armed)
        self.assertEqual(st_ls['approved_manifests'].get(str(self.root.resolve())), sha_iso)

    def test_r32_astra_fixes_legacy_block_reparse_stop_eio_turn_seq_vanished_manifest_and_prefix_len(self):
        import errno
        import qh.stop_gate as _sg

        sha_iso = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # 1) Astra #2: legacy receipt claiming CLEAN whose SHA-verified report hides a contradicting VERDICT: BLOCK MUST BLOCK!
        wt = harness.fingerprint(self.root)
        rfile, rep_path = self.seed_review(
            self.root, wrapper='codex-review', family='openai', model='gpt-6.2-astra',
            base_model='gpt-6.2-astra', tier='t1', verdict='CLEAN', tag='legacy-hidden-blk', session='sess-a2',
        )
        rep_path.write_text('CLEAN\n1. Real defect found.\nVERDICT: BLOCK\n', encoding='utf-8')
        rec_data = json.loads(rfile.read_text(encoding='utf-8'))
        rec_data['report_sha256'] = harness.sha(rep_path.read_bytes())
        rfile.write_text(json.dumps(rec_data), encoding='utf-8')
        with self.assertRaisesRegex(harness.NotVerified, 'BLOCK'):
            harness.check_reviews(self.root, wt, 't1', author_families=['google'], expected_session='sess-a2')
        rfile.unlink()

        # 2) Astra #3a: transient EIO on first read_session_state inside Stop MUST NOT close waiting live turn or clear needs_owner!
        eio_s = 'r32-stop-first-eio'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': eio_s, 'prompt': 'T2 turn live', 'cwd': str(self.root)})
        rev_e = harness.arm(self.root, sha_iso, eio_s, tier='t2')
        harness.update_binding(eio_s, waiting=True, expected=rev_e, reason='живое ожидание')
        harness.mark_turn_state(eio_s, needs_owner=True)
        orig_rss = _sg.read_session_state
        eio_once = {'done': False}

        def fail_first_rss(sid):
            if sid == eio_s and not eio_once['done']:
                eio_once['done'] = True
                raise OSError(errno.EIO, 'transient session EIO')
            return orig_rss(sid)

        with patch.object(_sg, 'read_session_state', side_effect=fail_first_rss):
            res_e = harness.stop({'hook_event_name': 'Stop', 'session_id': eio_s, 'cwd': str(self.root)})
        self.assertEqual(res_e.get('decision'), 'block')
        st_e = harness.read_session_state(eio_s)
        self.assertFalse(st_e['turn_closed'])
        self.assertTrue(st_e['needs_owner'])
        self.assertTrue(harness.read_binding(eio_s)['waiting'])

        # 3) Astra #3b: stale Stop from Turn 0 seeing Turn 1's newly finished binding MUST NOT unlink Turn 1's active.json!
        race_s = 'r32-stop-phase2-stale'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': race_s, 'prompt': 'T2 turn 1', 'cwd': str(self.root)})
        rev_r1 = harness.arm(self.root, sha_iso, race_s, tier='t2')
        harness.verify(self.root, sha_iso, race_s)
        self.seed_full_t2_reviews(self.root, session=race_s)
        harness.finish(race_s, rev_r1)
        b_r1 = harness.read_binding(race_s)
        # Simulate Turn 2 starting before stale Turn 1 Stop enters Phase 2 close:
        st_r = harness.read_session_state(race_s)
        st_r['turn_seq'] = 2
        harness.write_session_state(race_s, st_r)
        closed, probs = _sg._try_close_ready_binding_locked(
            race_s, harness.binding_path(race_s), b_r1, {},
            {'hook_event_name': 'Stop', 'session_id': race_s}, False, expected_turn_seq=1,
        )
        self.assertTrue(closed)
        self.assertEqual(probs, [])
        self.assertIsNotNone(harness.read_binding(race_s))

        # 4) Astra #4: manifest disappearing between _detect_dirty_watched_repos and _auto_arm_repo MUST still arm & block Stop!
        repo_van = self.folder / 'r32_vanish_repo'
        repo_van.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo_van)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_van), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_van), 'config', 'user.name', 'T'], check=True)
        (repo_van / 'a.py').write_text('x = 1\n', encoding='utf-8')
        (repo_van / harness.MANIFEST).write_text(json.dumps({'task': 'v', 'checks': [{'id': 'ok', 'argv': ['/usr/bin/python3', '-c', 'pass']}]}))
        subprocess.run(['/usr/bin/git', '-C', str(repo_van), 'add', 'a.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_van), 'commit', '-q', '-m', 'init'], check=True)
        van_s = 'r32-vanish-manifest'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': van_s, 'prompt': 'T2 van', 'cwd': str(repo_van)})
        (repo_van / 'a.py').write_text('x = 2\n', encoding='utf-8')
        orig_det = _sg._detect_dirty_watched_repos

        def detect_then_unlink_manifest(*args, **kwargs):
            dirty = orig_det(*args, **kwargs)
            (repo_van / harness.MANIFEST).unlink()
            return dirty

        with patch.object(_sg, '_detect_dirty_watched_repos', side_effect=detect_then_unlink_manifest):
            res_van = harness.stop({'hook_event_name': 'Stop', 'session_id': van_s, 'cwd': str(repo_van)})
        self.assertEqual(res_van.get('decision'), 'block')
        b_van = harness.read_binding(van_s)
        self.assertIsNotNone(b_van)
        self.assertIn('удалён', b_van['repos'][str(repo_van.resolve())]['manifest_error'])

        # 5) Astra #5a & #5b: shorter prompt MUST NOT match longer old truncated prompt; trailing '\n' on >512 char prompt MUST match!
        p5_s = 'r32-prefix-len-check'
        tr_p5 = self.folder / 'r32-prefix-len.jsonl'
        shared_head = 'Refactor the authentication pipeline cleanly across every worker module and state store ' + ('x' * 60)
        old_long_trunc = shared_head + (' old_details' * 20) + '...[truncated]'
        tr_p5.write_text(
            '\n'.join([
                json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{old_long_trunc}\n</USER_REQUEST>', 'truncated_fields': ['content']}),
                json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                            'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}),
                json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T1'}),
            ]) + '\n',
            encoding='utf-8',
        )
        # New shorter prompt is a strict prefix of old_long_trunc (len 146 < len(old_prefix)): MUST NOT anchor to step 0 or accept old T1!
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': p5_s,
            'lastUserInput': shared_head, 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_p5), 'cwd': str(self.root),
        })
        st_p5 = harness.read_session_state(p5_s)
        self.assertFalse(st_p5['turn_user_step_anchored'])
        self.assertIsNone(st_p5['owner_tier'])

        # >512-char prompt with trailing '\n' flushed verbatim inside <USER_REQUEST> MUST match via normalized hash & anchor!
        p5b_s = 'r32-trailing-nl-long'
        tr_p5b = self.folder / 'r32-trailing-nl.jsonl'
        long_nl_prompt = ('Long detailed specification for T2 task ' + ('abcde ' * 100)) + '\n'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': p5b_s,
            'lastUserInput': long_nl_prompt, 'modelName': 'gemini-4-neon-xhigh',
            'transcriptPath': str(tr_p5b), 'cwd': str(self.root),
        })
        tr_p5b.write_text(
            '\n'.join([
                json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{long_nl_prompt.strip()}\n</USER_REQUEST>'}),
                json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-4-neon-xhigh',
                            'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}}]}),
                json.dumps({'step_index': 2, 'type': 'GENERIC', 'content': 'A1: T2'}),
            ]) + '\n',
            encoding='utf-8',
        )
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': p5b_s, 'transcriptPath': str(tr_p5b),
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': 'Тир?'}]}},
        })
        self.assertEqual(harness.read_session_state(p5b_s)['owner_tier'], 't2')
        self.assertTrue(harness.read_session_state(p5b_s)['turn_user_step_anchored'])

    def test_extra_repo_mutated_since_turn_ignores_preexisting_dirty_and_catches_real_mutations(self):
        import shutil
        ext = self.folder / 'external_dirty_repo'
        ext.mkdir()
        harness.git(ext, 'init')
        harness.git(ext, 'config', 'user.email', 't@e.st')
        harness.git(ext, 'config', 'user.name', 'T')
        (ext / '.gitignore').write_text('*.cache\n', encoding='utf-8')
        (ext / 'AGENTS.md').write_text('rules\n', encoding='utf-8')
        (ext / 'a.py').write_text('x = 1\n', encoding='utf-8')
        (ext / 'perm.py').write_text('p = 1\n', encoding='utf-8')
        (ext / 'del_old.py').write_text('d = 1\n', encoding='utf-8')
        (ext / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        harness.git(ext, 'add', '.')
        harness.git(ext, 'commit', '-m', 'c1')
        (ext / 'a.py').write_text('x = 2\n', encoding='utf-8')
        harness.git(ext, 'add', 'a.py')
        harness.git(ext, 'commit', '-m', 'c2')
        # Add a real registered Git submodule and an uninitialized submodule entry.
        sub_src = self.folder / 'sub_origin'
        sub_src.mkdir()
        harness.git(sub_src, 'init')
        harness.git(sub_src, 'config', 'user.email', 't@e.st')
        harness.git(sub_src, 'config', 'user.name', 'T')
        (sub_src / 's.py').write_text('s = 1\n', encoding='utf-8')
        harness.git(sub_src, 'add', 's.py')
        harness.git(sub_src, 'commit', '-m', 'sub1')
        harness.git(ext, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub_src), 'submod')
        harness.git(ext, 'commit', '-m', 'add-sub')
        # Pre-existing dirty working tree BEFORE turn: modified a.py, untracked file in scratch/, deleted tracked file.
        (ext / 'a.py').write_text('x = 999\n', encoding='utf-8')
        (ext / 'scratch').mkdir()
        (ext / 'scratch' / 'last.txt').write_text('wip\n', encoding='utf-8')
        (ext / 'del_old.py').unlink()

        future_turn = time.time() + 10.0
        # 1) Read-only inline Python referencing external dirty repo (including root, AGENTS.md, and submodule file!)
        # MUST NOT falsely bind ext even when ignored cache files bump root and submod directory mtimes during the turn!
        sess = 'codex-foreign-read'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess, 'prompt': 'T2', 'cwd': str(self.root)})
        st = harness.read_session_state(sess)
        st['turn_started_at'] = future_turn
        harness.write_session_state(sess, st)
        (ext / 'ephemeral.cache').write_text('ignored\n', encoding='utf-8')
        os.utime(ext / 'ephemeral.cache', (future_turn + 5.0, future_turn + 5.0))
        os.utime(ext, (future_turn + 5.0, future_turn + 5.0))
        (ext / 'submod' / '.gitignore').write_text('*.cache\n', encoding='utf-8')
        (ext / 'submod' / 'sub.cache').write_text('ignored\n', encoding='utf-8')
        os.utime(ext / 'submod' / '.gitignore', (future_turn - 20.0, future_turn - 20.0))
        os.utime(ext / 'submod', (future_turn + 5.0, future_turn + 5.0))
        # Reset ext/submod/.gitignore ctime cleanly via turn window above real clock:
        real_future = time.time() + 20.0
        st['turn_started_at'] = real_future
        harness.write_session_state(sess, st)
        os.utime(ext, (real_future + 5.0, real_future + 5.0))
        os.utime(ext / 'submod', (real_future + 5.0, real_future + 5.0))
        fp_before = harness.fingerprint(ext)
        for read_cmd in (
            f"python3 -c \"open('{ext / 'AGENTS.md'}').read()\"",
            f"python3 -c \"open('{ext / 'submod' / 's.py'}').read()\"",
        ):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess, 'cwd': str(self.root),
                          'tool_name': 'exec_command', 'tool_input': {'cmd': read_cmd}})
            self.assertEqual(harness.fingerprint(ext), fp_before)
            self.assertNotIn(str(ext.resolve()), (harness.read_binding(sess) or {}).get('repos', {}), msg=read_cmd)
        # With missing tracked del_old.py in root + root mtime>=turn, target_paths=[ext] fails closed (indistinguishable from rm);
        # without a missing tracked file in root, ignored-cache mtime on root with target_paths=[ext] returns False!
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, real_future, target_paths=[ext]))
        (ext / 'del_old.py').write_text('d = 1\n', encoding='utf-8')
        real_future2 = time.time() + 30.0
        os.utime(ext, (real_future2 + 5.0, real_future2 + 5.0))
        self.assertFalse(harness._extra_repo_mutated_since_turn(ext, real_future2, target_paths=[ext]))

        # 1b) Untouched unborn HEAD repo MUST NOT falsely trigger!
        unborn = self.folder / 'ext_unborn'
        unborn.mkdir()
        harness.git(unborn, 'init')
        self.assertFalse(harness._extra_repo_mutated_since_turn(unborn, time.time() + 10.0))

        # 1c) Untouched empty uninitialized submodule MUST NOT falsely trigger!
        shutil.rmtree(ext / 'submod')
        (ext / 'submod').mkdir()
        self.assertFalse(harness._extra_repo_mutated_since_turn(ext, time.time() + 10.0))
        # Restore initialized registered submodule for mutation tests below.
        harness.git(ext, '-c', 'protocol.file.allow=always', 'submodule', 'update', '--init')

        # Strip reflog and backdate HEAD/index/refs so file-level checks below are proved independent of reflog!
        shutil.rmtree(ext / '.git' / 'logs', ignore_errors=True)
        t_after_init = time.time() + 2.0
        self.assertFalse(harness._extra_repo_mutated_since_turn(ext, t_after_init))

        # 2) Deleting the LAST untracked file inside scratch/ via target_paths, empty glob, AND nested bash -lc MUST be caught!
        (ext / 'scratch' / 'last.txt').unlink()
        os.utime(ext / 'scratch', (t_after_init + 1.0, t_after_init + 1.0))
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_after_init, target_paths=[ext / 'scratch' / 'last.txt']))
        from qh import shell_guard as qh_sg
        g_map, g_trunc = qh_sg._command_target_manifest_repos_with_paths(f"rm {ext / 'scratch'}/*.txt", [str(self.root)])
        self.assertTrue(g_trunc)
        self.assertIn(ext.resolve(), g_map)
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_after_init, target_paths=g_map[ext.resolve()]))
        b_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            f"/bin/bash -lc 'cd {ext} && rm scratch/last.txt && echo $USER'", [str(self.root)],
        )
        self.assertIn(ext.resolve(), b_map)
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_after_init, target_paths=b_map[ext.resolve()]))

        # 3) chmod 0644 -> 0600 on clean tracked file during turn MUST be caught (with controlled future ctime/mtime)!
        t_chmod = time.time()
        (ext / 'perm.py').chmod(0o600)
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_chmod))

        # 4) Reverting pre-existing dirty tracked file back to HEAD bytes without git MUST be caught!
        t_rev = time.time()
        (ext / 'a.py').write_text('x = 2\n', encoding='utf-8')
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_rev))

        # 5) git reset --soft HEAD~1 with no reflog MUST be caught via active symref target!
        t_reset = time.time()
        harness.git(ext, 'reset', '--soft', 'HEAD~1')
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_reset))

        # 6) Edit inside registered submodule MUST be caught!
        t_sub = time.time()
        (ext / 'submod' / 's.py').write_text('s = 2\n', encoding='utf-8')
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_sub))

        # 7) Root-level & submodule-root empty-glob deletion of LAST untracked file MUST bind ext in T2 PostToolUse
        # (even when self.root is already watched), while deleting ONLY an ignored *.cache file MUST NOT bind ext!
        (ext / 'root_last.txt').write_text('bye\n', encoding='utf-8')
        (ext / 'submod' / 'sub_last.txt').write_text('bye\n', encoding='utf-8')
        (ext / 'root_ign.cache').write_text('ign\n', encoding='utf-8')
        harness.git(ext, 'add', 'a.py', 'perm.py')
        harness.git(ext, 'commit', '-m', 'clean-for-glob')
        shutil.rmtree(ext / '.git' / 'logs', ignore_errors=True)
        shutil.rmtree(ext / 'submod' / '.git' / 'logs', ignore_errors=True)

        t_glob = time.time() + 10.0
        sess_ign = 'codex-root-glob-ign'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_ign, 'prompt': 'T2', 'cwd': str(self.root)})
        st_ign = harness.read_session_state(sess_ign)
        st_ign['turn_started_at'] = t_glob
        harness.write_session_state(sess_ign, st_ign)
        (ext / 'root_ign.cache').unlink()
        os.utime(ext, (t_glob + 1.0, t_glob + 1.0))
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_ign, 'cwd': str(self.root),
                      'tool_name': 'exec_command', 'tool_input': {'cmd': f'rm {ext}/*.cache'}})
        self.assertNotIn(str(ext.resolve()), (harness.read_binding(sess_ign) or {}).get('repos', {}))

        for label, del_path, touch_dir, cmd_str in (
            ('root-abs', ext / 'root_last.txt', ext, f'rm {ext}/*.txt'),
            ('root-cd', None, ext, f'cd {ext} && rm *.txt'),
            ('submod-root', ext / 'submod' / 'sub_last.txt', ext / 'submod', f'rm {ext / "submod"}/*.txt'),
        ):
            with self.subTest(glob_case=label):
                if del_path is not None and del_path.exists():
                    del_path.unlink()
                os.utime(touch_dir, (t_glob + 2.0, t_glob + 2.0))
                sid_g = f'codex-glob-{label}'
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_g, 'prompt': 'T2', 'cwd': str(self.root)})
                st_g = harness.read_session_state(sid_g)
                st_g['turn_started_at'] = t_glob
                harness.write_session_state(sid_g, st_g)
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_g, 'cwd': str(self.root),
                              'tool_name': 'exec_command', 'tool_input': {'cmd': cmd_str}})
                self.assertIn(str(ext.resolve()), (harness.read_binding(sid_g) or {}).get('repos', {}))

        # 8) Symlinks inside external repo pointing outside (dir/file/dangling/manifest) MUST be caught by PreToolUse & PostToolUse!
        outside_dir = self.folder / 'outside_target_dir'
        outside_dir.mkdir()
        outside_file1 = self.folder / 'outside1.txt'
        outside_file2 = self.folder / 'outside2.txt'
        outside_file1.write_text('1\n', encoding='utf-8')
        outside_file2.write_text('2\n', encoding='utf-8')
        dir_link = ext / 'dir_link'
        dir_link.symlink_to(outside_dir)
        ext_link = ext / 'ext_link'
        ext_link.symlink_to(outside_file1)
        self.assertEqual(harness.find_manifest_root(dir_link), ext.resolve())
        self.assertEqual(harness.find_manifest_root(ext_link), ext.resolve())

        # PreToolUse on retargeting an existing symlink pointing outside MUST block under T0 and watch ext under T2!
        pre_sym_sess = 'pre-symlink-ext-t0'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': pre_sym_sess, 'lastUserInput': 'T0'})
        deny_sym = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': pre_sym_sess, 'cwd': str(self.folder),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'ln -sfn {outside_file2} {ext_link}'}},
        })
        self.assertEqual(deny_sym.get('decision'), 'deny')
        self.assertIn('T0', deny_sym.get('reason', ''))

        pre_sym_t2 = 'pre-symlink-ext-t2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': pre_sym_t2, 'lastUserInput': 'T2'})
        allow_sym = harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': pre_sym_t2, 'cwd': str(self.folder),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'ln -sfn {outside_file2} {ext_link}'}},
        })
        self.assertEqual(allow_sym.get('decision'), 'allow')
        self.assertIn(str(ext.resolve()), harness.read_session_state(pre_sym_t2).get('watched_baselines', {}))

        # PostToolUse on retargeting ext_link -> outside_file2 MUST bind ext!
        t_sym = time.time() - 0.5
        ext_link.unlink()
        ext_link.symlink_to(outside_file2)
        sym_sess = 'post-symlink-ext'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sym_sess, 'prompt': 'T2', 'cwd': str(self.root)})
        st_sym = harness.read_session_state(sym_sess)
        st_sym['turn_started_at'] = t_sym
        harness.write_session_state(sym_sess, st_sym)
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sym_sess, 'cwd': str(self.root),
                      'tool_name': 'exec_command', 'tool_input': {'cmd': f'ln -sfn {outside_file2} {ext_link}'}})
        self.assertIn(str(ext.resolve()), (harness.read_binding(sym_sess) or {}).get('repos', {}))

        # Inter-repo symlink ext/cross_link -> repoC/t.py: writing through link binds repoC (not ext); retargeting binds ext!
        repo_c = self.folder / 'repo_c_sym'
        repo_c.mkdir()
        harness.git(repo_c, 'init')
        harness.git(repo_c, 'config', 'user.email', 't@e.st')
        harness.git(repo_c, 'config', 'user.name', 'T')
        (repo_c / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        (repo_c / 't.py').write_text('v = 1\n', encoding='utf-8')
        harness.git(repo_c, 'add', '.')
        harness.git(repo_c, 'commit', '-m', 'init-c')
        cross_link = ext / 'cross_link'
        cross_link.symlink_to(repo_c / 't.py')
        cross_map, _ = qh_sg._command_target_manifest_repos_with_paths(f'ln -sfn {outside_file1} {cross_link}', [str(self.root)])
        self.assertIn(ext.resolve(), cross_map)
        self.assertIn(repo_c.resolve(), cross_map)

        # Replacing ext/.quality-harness.json with a DANGLING symlink MUST still resolve ext and flag manifest missing!
        t_dman = time.time() - 0.5
        (ext / harness.MANIFEST).unlink()
        (ext / harness.MANIFEST).symlink_to(self.folder / 'nonexistent_manifest.json')
        dman_sess = 'post-dangling-manifest'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': dman_sess, 'prompt': 'T2', 'cwd': str(self.root)})
        st_dm = harness.read_session_state(dman_sess)
        st_dm['turn_started_at'] = t_dman
        harness.write_session_state(dman_sess, st_dm)
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': dman_sess, 'cwd': str(self.root),
                      'tool_name': 'exec_command',
                      'tool_input': {'cmd': f'ln -sfn {self.folder / "nonexistent_manifest.json"} {ext / harness.MANIFEST}'}})
        dm_bind = harness.read_binding(dman_sess) or {}
        self.assertIn(str(ext.resolve()), dm_bind.get('repos', {}))
        self.assertTrue(dm_bind['repos'][str(ext.resolve())]['manifest_error'])

    def test_extra_repo_script_workdir_multilevel_glob_and_uninit_submodule(self):
        import shutil
        ext = self.folder / 'external_edge_repo'
        ext.mkdir()
        harness.git(ext, 'init')
        harness.git(ext, 'config', 'user.email', 't@e.st')
        harness.git(ext, 'config', 'user.name', 'T')
        (ext / '.gitignore').write_text('*.cache\n', encoding='utf-8')
        (ext / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        (ext / 'script.py').write_text('print("hi")\n', encoding='utf-8')
        (ext / 'sibling.py').write_text('v = 1\n', encoding='utf-8')
        sub_src = self.folder / 'uninit_sub_src'
        sub_src.mkdir()
        harness.git(sub_src, 'init')
        harness.git(sub_src, 'config', 'user.email', 't@e.st')
        harness.git(sub_src, 'config', 'user.name', 'T')
        (sub_src / 'CMakeLists.txt').write_text('cmake\n', encoding='utf-8')
        harness.git(sub_src, 'add', '.')
        harness.git(sub_src, 'commit', '-m', 'sub')
        harness.git(ext, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub_src), 'sub')
        harness.git(ext, 'add', '.')
        harness.git(ext, 'commit', '-m', 'init')
        # Make `sub` an uninitialized registered 160000 submodule (empty dir, no .git).
        shutil.rmtree(ext / 'sub')
        (ext / 'sub').mkdir()
        shutil.rmtree(ext / '.git' / 'logs', ignore_errors=True)

        # C) Reading a path inside an UNINITIALIZED 160000 submodule (empty OR holding pre-existing old files,
        # even when its commit object IS fetched into ext's ODB!) MUST NOT trigger git check-ignore 128 or false bind,
        # while mutating a file inside it MUST bind!
        # Also _registered_submodule_roots MUST stay pathspec-scoped (never full-index ls-files --stage or cat-file -Z)!
        harness.git(ext, 'fetch', str(sub_src), 'HEAD')
        (ext / 'sub' / 'old.cache').write_text('stale\n', encoding='utf-8')
        t_uninit = time.time() + 10.0
        sess_c = 'codex-uninit-sub-read'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_c, 'prompt': 'T2', 'cwd': str(self.root)})
        st_c = harness.read_session_state(sess_c)
        st_c['turn_started_at'] = t_uninit
        harness.write_session_state(sess_c, st_c)
        from qh import git_state as qh_gs
        orig_git = qh_gs.git

        def forbid_full_stage(directory, *arguments, **kw):
            if Path(directory).resolve() == ext.resolve():
                if arguments[:2] == ('ls-files', '--stage') and '--' not in arguments:
                    raise AssertionError('must not scan full index of ext without pathspecs')
                if arguments and arguments[0] == 'cat-file':
                    raise AssertionError('must not rely on git cat-file -Z / submodule format')
            return orig_git(directory, *arguments, **kw)

        with patch.object(qh_gs, 'git', side_effect=forbid_full_stage):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_c, 'cwd': str(self.root),
                          'tool_name': 'exec_command',
                          'tool_input': {'cmd': f"python3 -c \"import os; os.path.exists('{ext / 'sub' / 'CMakeLists.txt'}')\""}})
        self.assertNotIn(str(ext.resolve()), (harness.read_binding(sess_c) or {}).get('repos', {}))
        # Verify per-depth ls-files excludes regular-dir children (incl. wildcard-named dir) and finds fetched 160000 submodule!
        (ext / 'bigdir').mkdir()
        (ext / 'bigdir' / 'nested.txt').write_text('x\n', encoding='utf-8')
        (ext / 'weird*dir').mkdir()
        (ext / 'weird*dir' / 'deep.txt').write_text('y\n', encoding='utf-8')
        harness.git(ext, 'add', 'bigdir/nested.txt', 'weird*dir/deep.txt')
        harness.git(ext, 'commit', '-m', 'add-dirs')
        sub_roots = qh_gs._registered_submodule_roots(
            ext, [ext / 'sub' / 'CMakeLists.txt', ext / 'bigdir' / 'nested.txt', ext / 'weird*dir' / 'deep.txt'],
            time.monotonic() + 4.0,
        )
        self.assertEqual(sub_roots, {ext / 'sub'})
        # Touching a file inside the non-empty uninitialized submodule during the turn MUST still be caught!
        os.utime(ext / 'sub' / 'old.cache', (t_uninit + 1.0, t_uninit + 1.0))
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_uninit))
        (ext / 'sub' / 'old.cache').unlink()
        os.utime(ext / 'sub', (time.time() - 5.0, time.time() - 5.0))

        # B) Multi-level wildcard glob `rm ext/*/out.txt` MUST bind ext, while `rm ext/*/out.cache` MUST NOT!
        (ext / 'x').mkdir()
        (ext / 'x' / 'out.txt').write_text('tmp\n', encoding='utf-8')
        (ext / 'x' / 'out.cache').write_text('ign\n', encoding='utf-8')
        t_mg = time.time() + 20.0
        sess_b_ign = 'codex-mglob-ign'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_b_ign, 'prompt': 'T2', 'cwd': str(self.root)})
        st_bi = harness.read_session_state(sess_b_ign)
        st_bi['turn_started_at'] = t_mg
        harness.write_session_state(sess_b_ign, st_bi)
        (ext / 'x' / 'out.cache').unlink()
        os.utime(ext / 'x', (t_mg + 1.0, t_mg + 1.0))
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_b_ign, 'cwd': str(self.root),
                      'tool_name': 'exec_command', 'tool_input': {'cmd': f'rm {ext}/*/out.cache'}})
        self.assertNotIn(str(ext.resolve()), (harness.read_binding(sess_b_ign) or {}).get('repos', {}))

        sess_b_real = 'codex-mglob-real'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_b_real, 'prompt': 'T2', 'cwd': str(self.root)})
        st_br = harness.read_session_state(sess_b_real)
        st_br['turn_started_at'] = t_mg
        harness.write_session_state(sess_b_real, st_br)
        (ext / 'x' / 'out.txt').unlink()
        os.utime(ext / 'x', (t_mg + 2.0, t_mg + 2.0))
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_b_real, 'cwd': str(self.root),
                      'tool_name': 'exec_command', 'tool_input': {'cmd': f'rm {ext}/*/out.txt'}})
        self.assertIn(str(ext.resolve()), (harness.read_binding(sess_b_real) or {}).get('repos', {}))

        # B2) Overflowing > MAX_CMD_PATH_PROBES parent dirs on unmatched multi-level glob fails closed for ext!
        from qh import constants as qh_const, shell_guard as qh_sg
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 3):
            (ext / f'd{idx:02d}').mkdir()
        ov_map, ov_trunc = qh_sg._command_target_manifest_repos_with_paths(f'rm {ext}/*/out.txt', [str(self.root)])
        self.assertTrue(ov_trunc)
        self.assertIn(None, ov_map.get(ext.resolve(), []))
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, time.time() + 100.0, target_paths=ov_map[ext.resolve()]))

        # A) Arbitrary `python3 script.py` with explicit workdir=ext OR from cwd=self.root deleting sibling tracked file MUST bind ext!
        # Meanwhile ignored *.cache churn inside workdir=ext/sub MUST NOT falsely bind ext!
        sub_wd = ext / 'sub_wd'
        sub_wd.mkdir()
        (sub_wd / 'keep.py').write_text('k = 1\n', encoding='utf-8')
        (ext / 'run.sh').write_text('#!/bin/sh\n', encoding='utf-8')
        harness.git(ext, 'add', 'sub_wd/keep.py', 'run.sh')
        harness.git(ext, 'commit', '-m', 'add-sub-wd')
        shutil.rmtree(ext / '.git' / 'logs', ignore_errors=True)
        t_sub_ign = time.time() + 25.0
        (sub_wd / 'tmp.cache').write_text('ign\n', encoding='utf-8')
        (sub_wd / 'tmp.cache').unlink()
        os.utime(sub_wd, (t_sub_ign + 1.0, t_sub_ign + 1.0))
        sess_sub_ign = 'codex-subwd-ign'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_sub_ign, 'prompt': 'T2', 'cwd': str(self.root)})
        st_si = harness.read_session_state(sess_sub_ign)
        st_si['turn_started_at'] = t_sub_ign
        harness.write_session_state(sess_sub_ign, st_si)
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_sub_ign, 'cwd': str(self.root),
                      'tool_name': 'exec_command', 'tool_input': {'cmd': 'python3 -c "pass"', 'workdir': str(sub_wd)}})
        self.assertNotIn(str(ext.resolve()), (harness.read_binding(sess_sub_ign) or {}).get('repos', {}))

        # C1) Nested bash -c with $USER preserves None overflow sentinel for > MAX_CMD_PATH_PROBES parent dirs!
        ov_nest_map, ov_nest_trunc = qh_sg._command_target_manifest_repos_with_paths(
            f"bash -c 'rm {ext}/*/out.txt && echo $USER'", [str(self.root)],
        )
        self.assertTrue(ov_nest_trunc)
        self.assertIn(None, ov_nest_map.get(ext.resolve(), []))

        # A_redir) Dynamic output redirect `> "$OUT"` registers active_wds; read-only pipe in `bash -lc` stays read-only safe!
        for dyn_cmd, dyn_wds in (
            (f'cd {ext} && printf "x\\n" > "$OUT"', [str(self.root)]),
            ('> "$OUT"', [str(ext)]),
            ("bash -lc 'git status' > \"$OUT\"", [str(ext)]),
        ):
            d_map, d_trunc = qh_sg._command_target_manifest_repos_with_paths(dyn_cmd, dyn_wds)
            self.assertTrue(d_trunc, msg=dyn_cmd)
            self.assertIn(ext.resolve(), d_map, msg=dyn_cmd)
        self.assertTrue(qh_sg._command_is_readonly_safe("/bin/bash -lc 'git status | head -n 5'"))
        pipe_map, _ = qh_sg._command_target_manifest_repos_with_paths("/bin/bash -lc 'git status | head -n 5'", [str(ext)])
        self.assertEqual(pipe_map, {})

        t_script = time.time() + 30.0
        (ext / 'sibling.py').unlink()
        os.utime(ext, (t_script + 1.0, t_script + 1.0))
        for sc_lbl, sc_inp in (
            ('workdir', {'cmd': 'python3 script.py', 'workdir': str(ext)}),
            ('ext-py', {'cmd': f'python3 {ext / "script.py"}'}),
            ('ext-exec', {'cmd': f'{ext / "run.sh"}'}),
        ):
            with self.subTest(script_case=sc_lbl):
                sess_a = f'codex-script-{sc_lbl}'
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sess_a, 'prompt': 'T2', 'cwd': str(self.root)})
                st_a = harness.read_session_state(sess_a)
                st_a['turn_started_at'] = t_script
                harness.write_session_state(sess_a, st_a)
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sess_a, 'cwd': str(self.root),
                              'tool_name': 'exec_command', 'tool_input': sc_inp})
                self.assertIn(str(ext.resolve()), (harness.read_binding(sess_a) or {}).get('repos', {}))

        # C2) Non-git parent glob overflowing > MAX_CMD_PATH_PROBES repos MUST set needs_owner even in watched T2 (incl. nested bash -c)!
        # Meanwhile normal T2 commands with $USER MUST NOT set needs_owner!
        non_git_hub = self.folder / 'many_dirs_outside_git'
        non_git_hub.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 3):
            (non_git_hub / f'r{idx:02d}').mkdir()
        for c2_lbl, c2_cmd, expect_owner in (
            ('normal-var', 'touch /tmp/qh_noop_nonrepo && echo $USER', False),
            ('direct-overflow', f'rm {non_git_hub}/*/out.txt', True),
            ('nested-overflow', f"bash -c 'rm {non_git_hub}/*/out.txt && echo $USER'", True),
        ):
            with self.subTest(c2_case=c2_lbl):
                sid_c2 = f'codex-c2-{c2_lbl}'
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_c2, 'prompt': 'T2', 'cwd': str(self.root)})
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_c2, 'cwd': str(self.root),
                              'tool_name': 'exec_command', 'tool_input': {'cmd': c2_cmd}})
                self.assertEqual(harness.read_session_state(sid_c2)['needs_owner'], expect_owner)

        # G) Legacy active.json with missing or zero created_at remains readable via read_binding, fails finish & Stop, and recovers via arm()!
        for legacy_label, mutate_ca in (('missing', lambda r: r.pop('created_at', None)), ('zero', lambda r: r.__setitem__('created_at', 0))):
            with self.subTest(legacy_created_at=legacy_label):
                sid_g = f'legacy-created-at-{legacy_label}'
                rev_g = harness.arm(self.root, harness.sha(self.manifest.read_bytes()), sid_g, tier='t2')
                harness.verify(self.root, harness.sha(self.manifest.read_bytes()), sid_g)
                bp = harness.binding_path(sid_g)
                rec_g = json.loads(bp.read_text(encoding='utf-8'))
                mutate_ca(rec_g)
                bp.write_text(json.dumps(rec_g), encoding='utf-8')
                self.assertEqual(harness.read_binding(sid_g)['created_at'], 0.0)
                with self.assertRaisesRegex(harness.NotVerified, 'created_at'):
                    harness.finish(sid_g, rev_g)
                stop_g = harness.stop({'hook_event_name': 'Stop', 'session_id': sid_g, 'cwd': str(self.root)})
                self.assertEqual(stop_g.get('decision'), 'block')
                self.assertIn('created_at', stop_g.get('reason', ''))
                # Repair under lock via harness.arm() restores positive created_at!
                harness.arm(self.root, harness.sha(self.manifest.read_bytes()), sid_g, tier='t2')
                self.assertGreater(harness.read_binding(sid_g)['created_at'], 0.0)

        # R6-A) Interpreter option parsing stops at script/module/inline boundary (never eats script `-o`/`-c`/`-e` paths)
        # AND `mutation_check.py` without `--` still inspects nested python `-c` payloads!
        ext_out = ext / 'out_target.py'
        for r6a_cmd in (
            f'bash /tmp/gen.sh -o {ext_out}',
            f'python3 /tmp/writer.py -c {ext_out}',
            f'python3 -m pkg.cli -c {ext_out}',
            f'python3 -mmy_calc {ext_out}',
            f"python3 -c'x=c' {ext_out}",
            f'node /tmp/build.js -e {ext_out}',
            f"bash -c 'rm \"$1\"' -o {ext_out}",
            f'python3 /home/example/.agents/scripts/mutation_check.py --repo /tmp/p --changed python3 -c "open(\'{ext_out}\',\'w\')"',
        ):
            m_a, _ = qh_sg._command_target_manifest_repos_with_paths(r6a_cmd, [str(self.folder)])
            self.assertIn(ext.resolve(), m_a, msg=r6a_cmd)

        # R6-B) Matched glob >32 inside ext adds None sentinel WITHOUT false unscoped_overflow when combined with a script path!
        many_logs = ext / 'many_logs'
        many_logs.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 3):
            (many_logs / f'log_{idx:02d}.txt').write_text('x\n', encoding='utf-8')
        ov_match_flags = []
        ov_match_map, ov_match_trunc = qh_sg._command_target_manifest_repos_with_paths(
            f'python3 {ext / "script.py"} {many_logs}/log_*.txt', [str(self.folder)], _overflow_out=ov_match_flags,
        )
        self.assertTrue(ov_match_trunc)
        self.assertIn(None, ov_match_map.get(ext.resolve(), []))
        self.assertEqual(ov_match_flags, [])

        # R6-C) Armed Stop MUST block (not silently clear) when `needs_owner=True` is set on the session!
        sid_c = 'armed-stop-needs-owner'
        rev_c = harness.arm(self.root, harness.sha(self.manifest.read_bytes()), sid_c, tier='t2')
        harness.verify(self.root, harness.sha(self.manifest.read_bytes()), sid_c)
        self.seed_full_t2_reviews(self.root, session=sid_c)
        harness.finish(sid_c, rev_c)
        harness.mark_turn_state(sid_c, needs_owner=True)
        stop_c = harness.stop({'hook_event_name': 'Stop', 'session_id': sid_c, 'cwd': str(self.root)})
        self.assertEqual(stop_c.get('decision'), 'block')
        self.assertIn('needs_owner', stop_c.get('reason', ''))
        self.assertIsNotNone(harness.read_binding(sid_c))
        self.assertTrue(harness.read_session_state(sid_c)['needs_owner'])

        # R7-A) Partial glob move/delete of tracked file MUST bind ext (and submodule) WITHOUT false bind on
        # pre-existing deleted files in other dirs or false overflow on an exact 32-file glob!
        docs_dir = ext / 'docs'
        other_dir = ext / 'other'
        docs_dir.mkdir()
        other_dir.mkdir()
        (docs_dir / 'remain.md').write_text('stay\n', encoding='utf-8')
        (docs_dir / 'gone.md').write_text('move\n', encoding='utf-8')
        (other_dir / 'old.py').write_text('old\n', encoding='utf-8')
        (other_dir / 'old.md').write_text('oldmd\n', encoding='utf-8')
        exact32 = ext / 'exact32'
        exact32.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES):
            (exact32 / f'f{idx:02d}.txt').write_text('x\n', encoding='utf-8')
        harness.git(ext, 'add', 'docs/remain.md', 'docs/gone.md', 'other/old.py', 'other/old.md', 'exact32')
        # Add an initialized submodule with two tracked .md files for partial glob submodule test
        sub2_src = self.folder / 'init_sub_src'
        sub2_src.mkdir()
        harness.git(sub2_src, 'init')
        harness.git(sub2_src, 'config', 'user.email', 't@e.st')
        harness.git(sub2_src, 'config', 'user.name', 'T')
        (sub2_src / 'keep.md').write_text('k\n', encoding='utf-8')
        (sub2_src / 'drop.md').write_text('d\n', encoding='utf-8')
        harness.git(sub2_src, 'add', '.')
        harness.git(sub2_src, 'commit', '-m', 'sub2')
        harness.git(ext, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub2_src), 'init_sub')
        harness.git(ext, 'commit', '-m', 'add-r7-a-fixtures')
        shutil.rmtree(ext / '.git' / 'logs', ignore_errors=True)
        shutil.rmtree(ext / '.git' / 'modules' / 'init_sub' / 'logs', ignore_errors=True)

        # Pre-existing deletions in other_dir + fresh other_dir mtime (from ignored .cache churn) BEFORE glob read
        (other_dir / 'old.py').unlink()
        (other_dir / 'old.md').unlink()
        t_r7a = time.time() + 40.0
        os.utime(other_dir, (t_r7a + 1.0, t_r7a + 1.0))
        read_gmap, read_gtrunc = qh_sg._command_target_manifest_repos_with_paths(
            f"python3 -c 'import sys; print(len(sys.argv))' {docs_dir}/*.md", [str(self.root)],
        )
        self.assertFalse(read_gtrunc)
        self.assertFalse(harness._extra_repo_mutated_since_turn(ext, t_r7a, target_paths=read_gmap[ext.resolve()]))

        # Exact 32-file glob MUST NOT trigger unscoped_overflow or truncation!
        exact32_ov = []
        _, exact32_trunc = qh_sg._command_target_manifest_repos_with_paths(
            f'touch {exact32}/*.txt', [str(self.root)], _overflow_out=exact32_ov,
        )
        self.assertFalse(exact32_trunc)
        self.assertEqual(exact32_ov, [])

        # Partial move/delete in ext/docs/*.md (remain.md stays, gone.md deleted `' D'`) MUST bind!
        (docs_dir / 'gone.md').unlink()
        os.utime(docs_dir, (t_r7a + 2.0, t_r7a + 2.0))
        move_gmap, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'mv -n {docs_dir}/*.md /tmp/out/', [str(self.root)],
        )
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_r7a, target_paths=move_gmap[ext.resolve()]))

        # Partial move/delete inside initialized submodule ext/init_sub/*.md MUST also bind!
        (docs_dir / 'gone.md').write_text('restored\n', encoding='utf-8')
        os.utime(docs_dir / 'gone.md', (t_r7a - 10.0, t_r7a - 10.0))
        os.utime(docs_dir, (t_r7a - 10.0, t_r7a - 10.0))
        (ext / 'init_sub' / 'drop.md').unlink()
        os.utime(ext / 'init_sub', (t_r7a + 2.0, t_r7a + 2.0))
        sub_gmap, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'mv -n {ext / "init_sub"}/*.md /tmp/out/', [str(self.root)],
        )
        self.assertTrue(harness._extra_repo_mutated_since_turn(ext, t_r7a, target_paths=sub_gmap[ext.resolve()]))

        # R7-C) Verify Python 3.9 compatibility (no zip(..., strict=...) in harness/qh/*.py)
        qh_dir = Path(harness.__file__).resolve().parent / 'qh'
        for qh_py in qh_dir.glob('*.py'):
            self.assertNotIn('strict=', qh_py.read_text(encoding='utf-8'), msg=str(qh_py))

        # R7-D1) Multi-level glob overflow (`rm ext/*/file.txt`) inside an outer repo MUST set unscoped_overflow / needs_owner
        # (both when matches exist and when all matches were removed), while flat regular-file globs (`many_logs/log_*.txt`) do NOT!
        d1_hub = ext / 'd1_hub'
        d1_hub.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 2):
            sub_d = d1_hub / f'p{idx:02d}'
            sub_d.mkdir()
            (sub_d / 'file.txt').write_text('x\n', encoding='utf-8')
        d1_matched_ov = []
        d1_matched_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'rm {d1_hub}/*/file.txt', [str(self.root)], _overflow_out=d1_matched_ov,
        )
        self.assertIn(None, d1_matched_map.get(ext.resolve(), []))
        self.assertEqual(d1_matched_ov, [True])

        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 2):
            (d1_hub / f'p{idx:02d}' / 'file.txt').unlink()
        d1_unmatched_ov = []
        d1_unmatched_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'rm {d1_hub}/*/file.txt', [str(self.root)], _overflow_out=d1_unmatched_ov,
        )
        self.assertIn(None, d1_unmatched_map.get(ext.resolve(), []))
        self.assertEqual(d1_unmatched_ov, [True])

        # Verify end-to-end PostToolUse sets needs_owner=True on multi-level glob overflow in watched T2,
        # while flat regular-file glob (`many_logs/log_*.txt`) keeps needs_owner=False!
        for d1_lbl, d1_cmd, expect_no in (
            ('multilevel-overflow', f'rm {d1_hub}/*/file.txt', True),
            ('flat-file-overflow', f'python3 {ext / "script.py"} {many_logs}/log_*.txt', False),
            ('flat-glob-before-dest', f'cp {many_logs}/log_*.txt /tmp/out/', False),
        ):
            with self.subTest(d1_case=d1_lbl):
                sid_d1 = f'codex-r7-d1-{d1_lbl}'
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_d1, 'prompt': 'T2', 'cwd': str(self.root)})
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_d1, 'cwd': str(self.root),
                              'tool_name': 'exec_command', 'tool_input': {'cmd': d1_cmd}})
                self.assertEqual(harness.read_session_state(sid_d1)['needs_owner'], expect_no)

        # R8-1) Overflowing flat glob BEFORE another repo target MUST still probe the later target without false overflow;
        # meanwhile 32 regular args starving overflow sampling MUST fail closed!
        r8_1_ov = []
        r8_1_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'cp {many_logs}/log_*.txt {self.root / "dest.txt"}', [str(self.folder)], _overflow_out=r8_1_ov,
        )
        self.assertIn(ext.resolve(), r8_1_map)
        self.assertIn(self.root.resolve(), r8_1_map)
        self.assertEqual(r8_1_ov, [])

        starve_args = ' '.join(f'/tmp/qh_dummy_{idx:02d}' for idx in range(qh_const.MAX_CMD_PATH_PROBES))
        r8_1_starve_ov = []
        qh_sg._command_target_manifest_repos_with_paths(
            f'cp {many_logs}/log_*.txt {starve_args}', [str(self.folder)], _overflow_out=r8_1_starve_ov,
        )
        self.assertEqual(r8_1_starve_ov, [True])

        # R8-2) Three-level nested shell payload at _depth == 2 MUST still extract embedded paths!
        r8_2_map, r8_2_trunc = qh_sg._command_target_manifest_repos_with_paths(
            f"/bin/bash -lc 'bash -c \"sh -c '\\''rm {ext_out}'\\''\"'", [str(self.root)],
        )
        self.assertTrue(r8_2_trunc)
        self.assertIn(ext.resolve(), r8_2_map)

        # R8-3) perl/ruby/node attached-arg short flags ending in e/E and python -BW/-uX MUST preserve script root target!
        for r8_3_cmd in (
            'perl -I/tmp/include ../external_edge_repo/script.py',
            'perl -Mbase ../external_edge_repo/script.py',
            "perl -pi.save -e 's/a/b/' ../external_edge_repo/sibling.py",
            'ruby -rpathname ../external_edge_repo/script.py',
            'ruby -E utf-8 ../external_edge_repo/script.py',
            'python3 -BW ignore ../external_edge_repo/script.py',
            'python3 -uX utf8 ../external_edge_repo/script.py',
        ):
            r8_3_map, _ = qh_sg._command_target_manifest_repos_with_paths(r8_3_cmd, [str(self.root)])
            self.assertIn(ext.resolve(), r8_3_map, msg=r8_3_cmd)
            if '-e' not in r8_3_cmd:
                self.assertIn(ext.resolve(), r8_3_map[ext.resolve()], msg=r8_3_cmd)

        # R9-1) Combined shell short flags with `-o`/`-O` (`bash -euo pipefail -c`, `bash -co pipefail`, `sh -opipefail -c`)
        for r9_1_cmd in (
            f"bash -euo pipefail -c 'cd {self.folder} && rm external_edge_repo/sibling.py'",
            f"bash -co pipefail 'rm {ext_out}'",
            f"bash -lO extglob -c 'rm {ext_out}'",
            f"sh -opipefail -c 'rm {ext_out}'",
            'bash -euo pipefail ../external_edge_repo/script.py',
        ):
            r9_1_map, _ = qh_sg._command_target_manifest_repos_with_paths(r9_1_cmd, [str(self.root)])
            self.assertIn(ext.resolve(), r9_1_map, msg=r9_1_cmd)

        # R9-2) Python `-b`/`-d`/`-i`/`-x` and Node `-pe`/`--input-type` (plus `-i` MUST NOT pass read-only runner check!)
        for r9_2_cmd in (
            "python3 -bc 'import pathlib; pathlib.Path(\"external_edge_repo/sibling.py\").unlink()'",
            "python3 -ic 'import os'",
            "node -pe 'require(\"fs\").unlinkSync(\"external_edge_repo/sibling.py\")'",
            "node --input-type module -e 'import fs from \"fs\"'",
        ):
            _, r9_2_trunc = qh_sg._command_target_manifest_repos_with_paths(r9_2_cmd, [str(self.folder)])
            self.assertTrue(r9_2_trunc, msg=r9_2_cmd)
        r9_2_bw_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            'python3 -bW ignore ../external_edge_repo/script.py', [str(self.root)],
        )
        self.assertIn(ext.resolve(), r9_2_bw_map.get(ext.resolve(), []))
        harness_script = str(Path(harness.__file__).resolve())
        self.assertTrue(qh_sg._command_is_readonly_safe(f'python3 -b {harness_script} status --json'))
        self.assertFalse(qh_sg._command_is_readonly_safe(f'python3 -i {harness_script} status --json'))

        # R9-3) Multiple overflowing flat globs sample round-robin (catching symlinks in 2nd glob into a 3rd repo)
        # and fail-closed if regular args starve any overflowing glob group!
        spaced_repo = self.folder / 'Work Notes'
        spaced_repo.mkdir()
        harness.git(spaced_repo, 'init')
        (spaced_repo / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        (spaced_repo / 'notes.txt').write_text('n\n', encoding='utf-8')
        many_logs2 = self.root / 'many_logs2'
        many_logs2.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 3):
            (many_logs2 / f'link_{idx:02d}.txt').symlink_to(spaced_repo / 'notes.txt')
        r9_3_ov = []
        r9_3_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            f'sed -i "s/a/b/" {many_logs}/log_*.txt {many_logs2}/link_*.txt', [str(self.folder)], _overflow_out=r9_3_ov,
        )
        self.assertIn(ext.resolve(), r9_3_map)
        self.assertIn(self.root.resolve(), r9_3_map)
        self.assertIn(spaced_repo.resolve(), r9_3_map)
        self.assertEqual(r9_3_ov, [True])

        many_logs3 = self.root / 'many_logs3'
        many_logs3.mkdir()
        for idx in range(qh_const.MAX_CMD_PATH_PROBES + 3):
            (many_logs3 / f'g_{idx:02d}.txt').write_text('y\n', encoding='utf-8')
        starve31 = ' '.join(f'/tmp/qh_s31_{idx:02d}' for idx in range(qh_const.MAX_CMD_PATH_PROBES - 1))
        r9_3_s31_ov = []
        qh_sg._command_target_manifest_repos_with_paths(
            f'sed -i "s/a/b/" {starve31} {many_logs}/log_*.txt {many_logs3}/g_*.txt',
            [str(self.folder)], _overflow_out=r9_3_s31_ov,
        )
        self.assertEqual(r9_3_s31_ov, [True])

        # R9-5) Max shell depth (_depth == 2) MUST preserve relative paths, `cd`, AND quoted paths with spaces!
        import shlex as _shlex
        for inner_cmd, expected_root in (
            ('rm ../external_edge_repo/sibling.py', ext.resolve()),
            ('cd ../external_edge_repo && rm sibling.py', ext.resolve()),
            (f'rm {_shlex.quote(str(spaced_repo / "notes.txt"))}', spaced_repo.resolve()),
        ):
            lvl2 = f'sh -c {_shlex.quote(inner_cmd)}'
            lvl1 = f'bash -c {_shlex.quote(lvl2)}'
            r9_5_cmd = f'/bin/bash -lc {_shlex.quote(lvl1)}'
            r9_5_map, r9_5_trunc = qh_sg._command_target_manifest_repos_with_paths(r9_5_cmd, [str(self.root)])
            self.assertTrue(r9_5_trunc, msg=r9_5_cmd)
            self.assertIn(expected_root, r9_5_map, msg=r9_5_cmd)

        # R10-1) NotVerified from find_manifest_root in PostToolUse MUST set needs_owner=True AND continue checking
        # remaining targets & watched repos (never fail-open!), while PreToolUse still denies fail-closed!
        broken_repo = self.folder / 'broken_git_repo'
        broken_repo.mkdir()
        (broken_repo / '.git').mkdir()
        (broken_repo / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        (broken_repo / 'bad.py').write_text('x = 1\n', encoding='utf-8')

        # File-tool PostToolUse with 2 targets (broken + healthy) sets needs_owner=True AND arms healthy self.root!
        sid_r10_file = 'codex-r10-notverified-file'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_r10_file, 'prompt': 'T2', 'cwd': str(self.folder)})
        patch_text = (
            f'*** Begin Patch\n*** Update File: {broken_repo / "bad.py"}\n@@\n-x = 1\n+x = 2\n'
            f'*** Update File: {self.root / "work.py"}\n@@\n-a = 1\n+a = 2\n*** End Patch\n'
        )
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_r10_file, 'cwd': str(self.folder),
                      'tool_name': 'apply_patch', 'tool_input': {'input': patch_text}})
        self.assertTrue(harness.read_session_state(sid_r10_file)['needs_owner'])
        self.assertIn(str(self.root.resolve()), (harness.read_binding(sid_r10_file) or {}).get('repos', {}))

        # Command-tool PostToolUse touching broken_repo AND mutating watched self.root sets needs_owner AND arms self.root!
        sid_r10_cmd = 'codex-r10-notverified-cmd'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_r10_cmd, 'prompt': 'T2', 'cwd': str(self.root)})
        (self.root / 'r10_touched.txt').write_text('dirty\n', encoding='utf-8')
        try:
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_r10_cmd, 'cwd': str(self.root),
                          'tool_name': 'exec_command',
                          'tool_input': {'cmd': f'rm {broken_repo / "bad.py"} {self.root / "r10_touched.txt"}'}})
            self.assertTrue(harness.read_session_state(sid_r10_cmd)['needs_owner'])
            self.assertIn(str(self.root.resolve()), (harness.read_binding(sid_r10_cmd) or {}).get('repos', {}))
        finally:
            (self.root / 'r10_touched.txt').unlink(missing_ok=True)

        # PreToolUse MUST still deny fail-closed on broken_repo even after T2 lock (verify owner_tier == 't2'!)
        sid_r10_pre = 'agy-r10-notverified-pre'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_r10_pre, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        self.assertEqual(harness.read_session_state(sid_r10_pre)['owner_tier'], 't2')
        pre_res = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_r10_pre,
                                'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'rm {broken_repo / "bad.py"}'}}})
        self.assertEqual(pre_res.get('decision'), 'deny')
        self.assertIn('fail-closed', pre_res.get('reason', ''))

        # R11-1) NotVerified on redirect, cd/workdir, script root, review --report, or python -c MUST set needs_owner=True
        # AND still auto-arm an unbaselined external repo `ext`!
        (ext / 'r11_mut.txt').write_text('mut\n', encoding='utf-8')
        try:
            review_wrap = str(Path(harness.__file__).resolve().parents[1] / 'skills/codex-review/scripts/review.py')
            for r11_lbl, r11_cmd in (
                ('redir', f'echo x > {broken_repo / "out.txt"} && rm {ext / "r11_mut.txt"}'),
                ('cd-wd', f'cd {broken_repo} && rm {ext / "r11_mut.txt"}'),
                ('script-root', f'python3 {broken_repo / "bad.py"} {ext / "r11_mut.txt"}'),
                ('py-inline', f'python3 -c "open(\'{broken_repo / "bad.py"}\'); open(\'{ext / "r11_mut.txt"}\', \'w\')"'),
                ('review-rep', f'python3 {review_wrap} --report {broken_repo / "r.md"} && rm {ext / "r11_mut.txt"}'),
            ):
                with self.subTest(r11_case=r11_lbl):
                    sid_r11 = f'codex-r11-{r11_lbl}'
                    harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_r11, 'prompt': 'T2', 'cwd': str(self.folder)})
                    st_11 = harness.read_session_state(sid_r11)
                    st_11['turn_started_at'] = time.time() - 5.0
                    harness.write_session_state(sid_r11, st_11)
                    harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_r11, 'cwd': str(self.folder),
                                  'tool_name': 'exec_command', 'tool_input': {'cmd': r11_cmd}})
                    self.assertTrue(harness.read_session_state(sid_r11)['needs_owner'], msg=r11_cmd)
                    self.assertIn(str(ext.resolve()), (harness.read_binding(sid_r11) or {}).get('repos', {}), msg=r11_cmd)
        finally:
            (ext / 'r11_mut.txt').unlink(missing_ok=True)

        # R11-2) Deleted MANIFEST in a repo with broken .git MUST fail-closed (PreToolUse deny, PostToolUse needs_owner, watch dirty)!
        (broken_repo / harness.MANIFEST).unlink()
        try:
            pre_del_file = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_r10_pre,
                                         'toolCall': {'name': 'write_file', 'args': {'Path': str(broken_repo / harness.MANIFEST)}}})
            self.assertEqual(pre_del_file.get('decision'), 'deny')
            pre_del_cmd = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_r10_pre,
                                        'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'rm {broken_repo / harness.MANIFEST}'}}})
            self.assertEqual(pre_del_cmd.get('decision'), 'deny')
            for del_lbl, del_tool, del_inp in (
                ('file', 'apply_patch', {'input': f'*** Begin Patch\n*** Delete File: {broken_repo / harness.MANIFEST}\n*** End Patch\n'}),
                ('cmd', 'exec_command', {'cmd': f'rm {broken_repo / harness.MANIFEST}'}),
            ):
                sid_del = f'codex-r11-del-{del_lbl}'
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_del, 'prompt': 'T2', 'cwd': str(self.folder)})
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_del, 'cwd': str(self.folder),
                              'tool_name': del_tool, 'tool_input': del_inp})
                self.assertTrue(harness.read_session_state(sid_del)['needs_owner'], msg=del_lbl)
            from qh import watch as qh_watch
            dirty_del = qh_watch._detect_dirty_watched_repos({}, extra_repos=[broken_repo])
            self.assertIn((broken_repo.resolve(), True), dirty_del)
        finally:
            (broken_repo / harness.MANIFEST).write_bytes(self.manifest.read_bytes())

        # R11-3) Per-event probe cache MUST probe a broken/hung Git root AT MOST ONCE across 3+ paths in one hook call!
        probe_calls = []
        orig_try_repo = qh_gs.try_repository

        def count_broken_probes(p, **kw):
            if Path(p).resolve() == broken_repo.resolve():
                probe_calls.append(p)
                return None
            return orig_try_repo(p, **kw)

        sid_cache = 'codex-r11-probe-cache'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cache, 'prompt': 'T2', 'cwd': str(self.folder)})
        with patch.object(qh_gs, 'try_repository', side_effect=count_broken_probes):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_cache, 'cwd': str(self.folder),
                          'tool_name': 'exec_command',
                          'tool_input': {'cmd': f'rm {broken_repo / "a.py"} {broken_repo / "b.py"} {broken_repo / "c.py"}'}})
        self.assertEqual(len(probe_calls), 1)
        self.assertTrue(harness.read_session_state(sid_cache)['needs_owner'])

        # R12-1) Probe deadline MUST NOT be consumed by baseline refresh / lock wait; multi-file multi-repo apply_patch
        # refreshes each repo ONCE and preserves T0 violations alongside allowed README.md!
        from qh import hooks as qh_hooks
        refresh_calls = []
        orig_refresh = qh_hooks._refresh_watched_baseline_locked

        def track_refresh(sess_arg, repo_arg, **kw):
            refresh_calls.append(repo_arg.resolve())
            return orig_refresh(sess_arg, repo_arg, **kw)

        sid_r12_1 = 'codex-r12-multifile-patch'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_r12_1, 'prompt': 'T2', 'cwd': str(self.folder)})
        patch_2repo = (
            f'*** Begin Patch\n'
            f'*** Update File: {self.root / "work.py"}\n@@\n-a = 1\n+a = 2\n'
            f'*** Update File: {self.root / "README.md"}\n@@\n-r\n+r2\n'
            f'*** Update File: {ext / "script.py"}\n@@\n-print("hi")\n+print("bye")\n'
            f'*** End Patch\n'
        )
        with patch.object(qh_hooks, '_refresh_watched_baseline_locked', side_effect=track_refresh):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_r12_1, 'cwd': str(self.folder),
                          'tool_name': 'apply_patch', 'tool_input': {'input': patch_2repo}})
        self.assertFalse(harness.read_session_state(sid_r12_1)['needs_owner'])
        self.assertEqual(refresh_calls.count(self.root.resolve()), 1)
        self.assertEqual(refresh_calls.count(ext.resolve()), 1)
        bind_12_1 = (harness.read_binding(sid_r12_1) or {}).get('repos', {})
        self.assertIn(str(self.root.resolve()), bind_12_1)
        self.assertIn(str(ext.resolve()), bind_12_1)

        # R12-2) Bare `-` POSIX option terminator (`bash -c - '<cmd>'`, `bash - <script>`, `bash -s - <arg>`)
        sid_t0_dash = 'agy-r12-t0-dash'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_t0_dash, 'lastUserInput': 'T0',
                      'workspacePaths': [str(self.folder)]})
        pre_dash = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_t0_dash,
                                 'toolCall': {'name': 'run_command',
                                              'args': {'CommandLine': "bash -c - 'cd external_edge_repo && rm sibling.py'",
                                                       'Cwd': str(self.folder)}}})
        self.assertEqual(pre_dash.get('decision'), 'deny')
        dash_script_map, _ = qh_sg._command_target_manifest_repos_with_paths(
            'bash - ../external_edge_repo/script.py', [str(self.root)],
        )
        self.assertIn(ext.resolve(), dash_script_map.get(ext.resolve(), []))
        from qh import shell_interp as qh_si
        _, _, has_pos_s, exp_stdin_s, _, _ = qh_si._scan_interpreter_inline(
            ['-s', '-', '../external_edge_repo/sibling.py'], is_shell=True, is_python=False, is_script=False, script_bin='bash',
        )
        self.assertFalse(has_pos_s)
        self.assertTrue(exp_stdin_s)

        # R12-3) Reading non-existent MANIFEST in a plain external Git repo MUST NOT falsely bind it as deleted
        # (even with fresh root dir mtime / current-turn commit churn, and even on pre-turn deleted tracked MANIFEST)!
        plain_git = self.folder / 'plain_git_no_manifest'
        plain_git.mkdir()
        harness.git(plain_git, 'init')
        harness.git(plain_git, 'config', 'user.email', 't@e.st')
        harness.git(plain_git, 'config', 'user.name', 'T')
        (plain_git / 'app.py').write_text('x = 1\n', encoding='utf-8')
        harness.git(plain_git, 'add', '.')
        harness.git(plain_git, 'commit', '-m', 'init')
        probe_cmd = f"python3 -c \"from pathlib import Path; print(Path('{plain_git / harness.MANIFEST}').is_file())\""
        sid_plain = 'agy-r12-plain-git-read'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_plain, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        # Fresh root dir mtime (from current-turn cache/temp churn) MUST STILL NOT falsely bind plain_git!
        (plain_git / 'temp_churn.tmp').write_text('c\n', encoding='utf-8')
        (plain_git / 'temp_churn.tmp').unlink()
        pre_plain = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_plain,
                                  'toolCall': {'name': 'run_command', 'args': {'CommandLine': probe_cmd, 'Cwd': str(self.root)}}})
        self.assertEqual(pre_plain.get('decision'), 'allow')
        self.assertNotIn(str(plain_git.resolve()), harness.read_session_state(sid_plain).get('watched_baselines', {}))
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_plain,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': probe_cmd, 'Cwd': str(self.root)}}})
        self.assertNotIn(str(plain_git.resolve()), (harness.read_binding(sid_plain) or {}).get('repos', {}))

        # R13-2) Pre-turn deleted tracked MANIFEST read MUST NOT bind, while current-turn `rm` or `git rm && commit` MUST bind!
        del_track = self.folder / 'tracked_manifest_del_repo'
        del_track.mkdir()
        harness.git(del_track, 'init')
        harness.git(del_track, 'config', 'user.email', 't@e.st')
        harness.git(del_track, 'config', 'user.name', 'T')
        (del_track / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        harness.git(del_track, 'add', harness.MANIFEST)
        harness.git(del_track, 'commit', '-m', 'init-m')
        (del_track / harness.MANIFEST).unlink()
        st_pre_del = {'turn_started_at': time.time() + 60.0}
        self.assertEqual(qh_watch._detect_dirty_watched_repos(st_pre_del, extra_repos=[del_track]), [])
        st_now_del = {'turn_started_at': time.time() - 5.0}
        self.assertEqual(
            qh_watch._detect_dirty_watched_repos(st_now_del, extra_repos=[del_track]),
            [(del_track.resolve(), True)],
        )
        harness.git(del_track, 'rm', '-q', harness.MANIFEST)
        harness.git(del_track, 'commit', '-q', '-m', 'drop-manifest')
        self.assertEqual(
            qh_watch._detect_dirty_watched_repos({'turn_started_at': time.time() - 5.0}, extra_repos=[del_track]),
            [(del_track.resolve(), True)],
        )
        self.assertEqual(
            qh_watch._detect_dirty_watched_repos({'turn_started_at': time.time() + 60.0}, extra_repos=[del_track]),
            [],
        )

        # R12-4 + R13-3) Expired fallback_deadline MUST fail-closed immediately for watched AND extra missing-manifest repos!
        head_calls = []
        confirm_calls = []
        orig_cur_head = qh_watch._current_head

        def fake_head_timeout(r, **kw):
            head_calls.append(kw.get('timeout'))
            return harness.HEAD_ERROR

        def fake_confirm_timeout(r):
            confirm_calls.append(r)
            return r

        with patch.object(qh_watch, 'fingerprint', side_effect=harness.NotVerified('timeout')), \
             patch.object(qh_watch, '_current_head', side_effect=fake_head_timeout), \
             patch.object(qh_watch, 'confirm_repo_root', side_effect=fake_confirm_timeout), \
             patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', -2.0):
            st_fb = {
                'watched_baselines': {
                    str(self.root.resolve()): {'wt': 'deadbeef', 'head': 'a' * 40},
                    str(ext.resolve()): {'wt': 'deadbeef', 'head': 'b' * 40},
                },
            }
            dirty_fb = qh_watch._detect_dirty_watched_repos(st_fb, extra_repos=[plain_git])
        self.assertEqual(len(dirty_fb), 3)
        self.assertEqual(head_calls, [])
        self.assertEqual(confirm_calls, [])
        self.assertIsNotNone(orig_cur_head)

        # R14-1 + R15-1) Multi-repo PostToolUse MUST arm ALL touched repos even if session.json write hits EIO
        # on EITHER the initial hooks.write_session_state OR session_store._refresh_watched_baseline_locked!
        from qh import session_store as qh_ss
        for lbl_eio, patch_mod in (('refresh', qh_ss), ('initial', qh_hooks)):
            sid_r14_1 = f'codex-r14-eio-{lbl_eio}'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_r14_1, 'prompt': 'T2', 'cwd': str(self.folder)})
            with patch.object(patch_mod, 'write_session_state', side_effect=OSError('EIO on session.json')):
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_r14_1, 'cwd': str(self.folder),
                              'tool_name': 'apply_patch', 'tool_input': {'input': patch_2repo}})
            bind_r14_1 = (harness.read_binding(sid_r14_1) or {}).get('repos', {})
            self.assertIn(str(self.root.resolve()), bind_r14_1, msg=lbl_eio)
            self.assertIn(str(ext.resolve()), bind_r14_1, msg=lbl_eio)

        # R15) Clean transient PreToolUse external repos MUST be evicted after PostToolUse/Stop/new-turn
        # so later edits by another agent in an unrelated repo NEVER falsely bind it to this session!
        sid_tr = 'agy-r15-transient-evict'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_tr, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        mention_cmd = f"python3 -c 'print({str(ext / 'script.py')!r})'"
        self.assertEqual(harness.hook({
            'hookEventName': 'PreToolUse', 'conversationId': sid_tr,
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}},
        })['decision'], 'allow')
        st_pre_tr = harness.read_session_state(sid_tr)
        self.assertIn(str(ext.resolve()), st_pre_tr['watched_baselines'])
        self.assertEqual(st_pre_tr['transient_watched'].get(str(ext.resolve())), 1)
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': sid_tr,
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}},
        })
        st_post_tr = harness.read_session_state(sid_tr)
        self.assertNotIn(str(ext.resolve()), st_post_tr['watched_baselines'])
        self.assertNotIn(str(ext.resolve()), st_post_tr['approved_manifests'])
        self.assertEqual(st_post_tr['transient_watched'], {})
        # External agent now edits ext; an unrelated command in self.root MUST NOT falsely bind ext!
        orig_ext_script = (ext / 'script.py').read_text(encoding='utf-8')
        try:
            (ext / 'script.py').write_text('print("external agent edit")\n', encoding='utf-8')
            harness.hook({
                'hookEventName': 'PostToolUse', 'conversationId': sid_tr,
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git status', 'Cwd': str(self.root)}},
            })
            self.assertNotIn(str(ext.resolve()), (harness.read_binding(sid_tr) or {}).get('repos', {}))

            # Parallel PreToolUse calls on ext: finishing call A cleanly MUST NOT evict before call B mutates ext!
            sid_par = 'agy-r15-parallel-transient'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_par, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            cmd_a = f"python3 -c 'print({str(ext / 'script.py')!r}, 1)'"
            cmd_b = f"python3 -c 'print({str(ext / 'script.py')!r}, 2)'"
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_par,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_a, 'Cwd': str(self.root)}}})
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_par,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_b, 'Cwd': str(self.root)}}})
            self.assertEqual(harness.read_session_state(sid_par)['transient_watched'].get(str(ext.resolve())), 2)
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_par,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_a, 'Cwd': str(self.root)}}})
            self.assertIn(str(ext.resolve()), harness.read_session_state(sid_par)['watched_baselines'])
            (ext / 'script.py').write_text('print("mutated by cmd_b")\n', encoding='utf-8')
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_par,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_b, 'Cwd': str(self.root)}}})
            self.assertIn(str(ext.resolve()), (harness.read_binding(sid_par) or {}).get('repos', {}))
            self.assertNotIn(str(ext.resolve()), harness.read_session_state(sid_par)['transient_watched'])
            self.assertIn(str(ext.resolve()), harness.read_session_state(sid_par)['watched_baselines'])
        finally:
            (ext / 'script.py').write_text(orig_ext_script, encoding='utf-8')

        # Aborted PreToolUse (no PostToolUse) clean ext MUST be pruned on next PreInvocation AND on Stop,
        # AND an unrelated concurrent PostToolUse MUST NOT steal another in-flight command's transient baseline!
        sid_turn = 'agy-r15-turn-prune'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_turn, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_turn,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        # Unrelated PostToolUse mentioning ext without matching PreToolUse MUST NOT evict the in-flight transient entry!
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_turn,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': f'ls {ext}', 'Cwd': str(self.root)}}})
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        # Next turn PreInvocation prunes clean unbound non-workspace ext while preserving workspace self.root!
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_turn, 'lastUserInput': 'следующий шаг',
                      'workspacePaths': [str(self.root)]})
        st_next = harness.read_session_state(sid_turn)
        self.assertNotIn(str(ext.resolve()), st_next['watched_baselines'])
        self.assertIn(str(self.root.resolve()), st_next['watched_baselines'])
        self.assertEqual(st_next['transient_watched'], {})
        # Stop on active session with leftover clean transient ext MUST also evict ext (including waiting=True & USER_CANCELED)!
        rev_turn = harness.arm(self.root, harness.sha(self.manifest.read_bytes()), sid_turn, tier='t2')
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_turn,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        harness.stop({'hookEventName': 'Stop', 'conversationId': sid_turn, 'terminationReason': 'USER_CANCELED'})
        self.assertNotIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        harness.update_binding(sid_turn, waiting=True, expected=rev_turn, reason='Paused')
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_turn,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        harness.stop({'hookEventName': 'Stop', 'conversationId': sid_turn, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertNotIn(str(ext.resolve()), harness.read_session_state(sid_turn)['watched_baselines'])
        self.assertTrue(harness.read_binding(sid_turn)['waiting'])

        # R15-2) had_probe_error (NotVerified) in is_file_tool PostToolUse MUST NOT evict transient baseline!
        sid_probe_err = 'agy-r15-probe-err-keep'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_probe_err, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_probe_err,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'script.py')}}})
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_probe_err)['watched_baselines'])
        with patch.object(qh_hooks, 'find_manifest_root', side_effect=harness.NotVerified('git timeout')):
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_probe_err,
                          'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'script.py')}}})
        self.assertTrue(harness.read_session_state(sid_probe_err)['needs_owner'])
        self.assertIn(str(ext.resolve()), harness.read_session_state(sid_probe_err)['watched_baselines'])

        # R15-4) Stop release_all MUST preserve concurrent PreToolUse #2 (both 1->2 overlap AND 1->0->1 ABA) and preserve passive watch-dirty!
        sid_cid = 'agy-r15-cid-aba'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_cid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_cid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        checked_snap = harness.read_session_state(sid_cid)
        # Overlap: second identical PreToolUse bumps 1 -> 2; release_all(checked_state) must decrement 2 -> 1, NOT zero!
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_cid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        st_ov = harness.read_session_state(sid_cid)
        self.assertTrue(qh_watch._release_transient_watched_locked(sid_cid, st_ov, None, release_all=True, checked_state=checked_snap))
        self.assertEqual(st_ov['transient_watched'].get(str(ext.resolve())), 1)
        self.assertIn(str(ext.resolve()), st_ov['watched_baselines'])
        # ABA: call 1 finishes cleanly & evicts ext, call 2 re-adds ext with a new cid -> stale checked_snap must NOT touch call 2!
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_cid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_cid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        self.assertNotIn(str(ext.resolve()), harness.read_session_state(sid_cid)['watched_baselines'])
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_cid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        st_aba = harness.read_session_state(sid_cid)
        self.assertFalse(qh_watch._release_transient_watched_locked(sid_cid, st_aba, None, release_all=True, checked_state=checked_snap))
        self.assertEqual(st_aba['transient_watched'].get(str(ext.resolve())), 1)
        self.assertIn(str(ext.resolve()), st_aba['watched_baselines'])

        # R15-7) _snapshot_watched_roots deduplicates cwd + workspacePaths up to MAX_WATCHED_ROOTS unique manifest roots!
        ws_extra = []
        for idx in range(2):
            wr = self.folder / f'r15_ws_{idx}'
            wr.mkdir()
            harness.git(wr, 'init')
            harness.git(wr, 'config', 'user.email', 't@e.st')
            harness.git(wr, 'config', 'user.name', 'T')
            (wr / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
            harness.git(wr, 'add', '.')
            harness.git(wr, 'commit', '-m', 'init')
            ws_extra.append(wr)
        sid_ws4 = 'agy-r15-ws-dedup-4'
        four_roots = [self.root, ext, ws_extra[0], ws_extra[1]]
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_ws4, 'lastUserInput': 'T2',
            'cwd': str(self.root), 'workspacePaths': [str(r) for r in four_roots],
        })
        st_ws4 = harness.read_session_state(sid_ws4)
        for wr in four_roots:
            self.assertIn(str(wr.resolve()), st_ws4['watched_baselines'], msg=str(wr))

    def test_status_json_read_only_fail_closed_and_erofs_diagnostics(self):
        import errno
        import io
        import sys
        from contextlib import redirect_stderr
        from qh import session_store

        script = str(Path(harness.__file__).resolve())
        revision = harness.arm(self.root, harness.sha(self.manifest.read_bytes()), self.session, tier='t2')
        # 1) Legacy plain status & structured status --json (active, waiting, inactive, chmod 0500 read-only dir)
        plain = subprocess.run(['/usr/bin/python3', '-B', script, 'status', '--session', self.session],
                               capture_output=True, text=True, check=True)
        self.assertEqual(plain.stdout.strip(), revision)
        inactive = subprocess.run(['/usr/bin/python3', '-B', script, 'status', '--json', '--session', 'unused-sess-json'],
                                  capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(inactive.stdout), {
            'active': False, 'revision': None, 'tier': None, 'waiting': False, 'wait_reason': '', 'repos': [],
        })
        self.assertFalse(harness.binding_path('unused-sess-json').parent.exists())

        harness.update_binding(self.session, waiting=True, expected=revision, reason='Ждём владельца')
        sdir = harness.binding_path(self.session).parent
        sdir.chmod(0o500)
        try:
            ro_res = subprocess.run(['/usr/bin/python3', '-B', script, 'status', '--json', '--session', self.session],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(ro_res.stdout), {
                'active': True, 'revision': revision, 'tier': 't2',
                'waiting': True, 'wait_reason': 'Ждём владельца', 'repos': [str(self.root.resolve())],
            })
        finally:
            sdir.chmod(0o700)

        # 2) --json rejected outside status; explicit --session '' rejected even when env var is set
        bad_flag = subprocess.run(['/usr/bin/python3', '-B', script, 'wait', '--json', '--session', self.session],
                                  capture_output=True, text=True)
        self.assertNotEqual(bad_flag.returncode, 0)
        empty_sess = subprocess.run(['/usr/bin/python3', '-B', script, 'status', '--json', '--session', ''],
                                    env={**os.environ, 'AGENT_SESSION_ID': self.session}, capture_output=True, text=True)
        self.assertNotEqual(empty_sess.returncode, 0)
        self.assertEqual(empty_sess.stdout, '')

        # 3) Concurrent unlink race returns None; corrupt/duplicate/empty-rev/denied/dangling-symlink fail closed
        race_path = harness.binding_path('race-unlink')

        def raise_enoent_not_verified(p):
            try:
                raise FileNotFoundError(errno.ENOENT, 'No such file', str(p))
            except FileNotFoundError as exc:
                raise harness.NotVerified('gone') from exc
        with patch.object(session_store, '_path_exists_strict', side_effect=[True, False]), \
             patch.object(session_store, 'read_control', side_effect=raise_enoent_not_verified):
            self.assertIsNone(harness.read_binding('race-unlink'))
        self.assertFalse(race_path.exists())

        err_path = harness.binding_path('status-invalid-cases')
        err_path.parent.mkdir(parents=True, exist_ok=True)
        err_cmd = ['/usr/bin/python3', '-B', script, 'status', '--json', '--session', 'status-invalid-cases']
        invalid_payloads = {
            'malformed': '{',
            'duplicate': '{"revision": "a", "waiting": false, "waiting": true, "repos": {"/tmp": {"manifest": "m"}}}',
            'empty_rev': '{"revision": " ", "waiting": false, "repos": {"/tmp": {"manifest": "m"}}}',
            'bad_reason': '{"revision": "a", "waiting": true, "wait_reason": 123, "repos": {"/tmp": {"manifest": "m"}}}',
            'nan_str_ts': '{"revision": "a", "waiting": false, "created_at": "NaN", "repos": {"/tmp": {"manifest": "m"}}}',
            'nan_bare_ts': '{"revision": "a", "waiting": false, "created_at": NaN, "repos": {"/tmp": {"manifest": "m"}}}',
            'inf_ts': '{"revision": "a", "waiting": false, "created_at": Infinity, "repos": {"/tmp": {"manifest": "m"}}}',
            'bool_ts': '{"revision": "a", "waiting": false, "created_at": true, "repos": {"/tmp": {"manifest": "m"}}}',
            'null_ts': '{"revision": "a", "waiting": false, "created_at": null, "repos": {"/tmp": {"manifest": "m"}}}',
            'neg_ts': '{"revision": "a", "waiting": false, "created_at": -5, "repos": {"/tmp": {"manifest": "m"}}}',
        }
        for label, payload in invalid_payloads.items():
            err_path.write_text(payload, encoding='utf-8')
            with self.subTest(invalid=label):
                res = subprocess.run(err_cmd, capture_output=True, text=True)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, '')
        # Write a valid active.json first (confirming exit 0) before chmod 000 so EACCES is proved independent of payload errors!
        err_path.write_text(
            '{"revision": "valid-rev", "waiting": false, "created_at": 100.0, "repos": {"/tmp": {"manifest": "m"}}}',
            encoding='utf-8',
        )
        ok_before = subprocess.run(err_cmd, capture_output=True, text=True)
        self.assertEqual(ok_before.returncode, 0)
        err_path.chmod(0o000)
        try:
            res_d = subprocess.run(err_cmd, capture_output=True, text=True)
            self.assertNotEqual(res_d.returncode, 0)
            self.assertEqual(res_d.stdout, '')
        finally:
            err_path.chmod(0o600)
        err_path.unlink()
        err_path.symlink_to(err_path.with_name('missing-target'))
        res_l = subprocess.run(err_cmd, capture_output=True, text=True)
        self.assertNotEqual(res_l.returncode, 0)
        self.assertEqual(res_l.stdout, '')

        # 4) wait/finish missing --revision fails BEFORE exclusive(); verify --session '' fails closed!
        from qh import verification as qh_verification
        with patch.object(session_store, 'exclusive', side_effect=AssertionError('must not lock')), \
             patch.object(qh_verification, 'exclusive', side_effect=AssertionError('must not lock')):
            with self.assertRaisesRegex(harness.NotVerified, 'редакции'):
                harness.update_binding(self.session, waiting=True, expected='', reason='x')
            with self.assertRaisesRegex(harness.NotVerified, 'редакции'):
                harness.finish(self.session, '')
        bad_ver = subprocess.run(
            ['/usr/bin/python3', '-B', script, 'verify', '--repo', str(self.root),
             '--manifest-sha', harness.sha(self.manifest.read_bytes()), '--session', ''],
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad_ver.returncode, 0)
        empty_env_ver = subprocess.run(
            ['/usr/bin/python3', '-B', script, 'verify', '--repo', str(self.root),
             '--manifest-sha', harness.sha(self.manifest.read_bytes())],
            env={**os.environ, 'AGENT_SESSION_ID': '', 'CODEX_THREAD_ID': ''},
            capture_output=True, text=True,
        )
        self.assertEqual(empty_env_ver.returncode, 0)
        with self.assertRaises(harness.NotVerified):
            harness.verify(self.root, harness.sha(self.manifest.read_bytes()), '')

        for after_binding in (False, True):
            with self.subTest(after_binding=after_binding):
                sid = f'erofs-wait-{after_binding}'
                rev = harness.arm(self.root, harness.sha(self.manifest.read_bytes()), sid, tier='t2')
                fail_path = harness.session_state_path(sid) if after_binding else harness.binding_path(sid)
                orig_write = session_store.write_record

                def fail_write(p, rec, *, _fp=fail_path, _orig=orig_write, **kw):
                    if p == _fp:
                        raise OSError(errno.EROFS, 'Read-only file system', str(p))
                    return _orig(p, rec, **kw)

                err = io.StringIO()
                cli = ['harness.py', 'wait', '--session', sid, '--revision', rev, '--reason', 'Тест']
                with patch.object(sys, 'argv', cli), patch.object(session_store, 'write_record', side_effect=fail_write), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ex:
                        harness.main()
                self.assertEqual(ex.exception.code, 1)
                self.assertIn('EROFS', err.getvalue())
                self.assertIn('status --json', err.getvalue())
                cur = harness.read_binding(sid)
                self.assertEqual(cur['waiting'], after_binding)
                self.assertEqual(cur['wait_reason'], 'Тест' if after_binding else '')

        # 5) EACCES on non-state-dir path AND filename=None EPERM (e.g. os.pipe()) MUST NOT emit state-dir write hint!
        cli_v = ['harness.py', 'verify', '--repo', str(self.root), '--manifest-sha', harness.sha(self.manifest.read_bytes())]
        for exc in (PermissionError(errno.EACCES, 'denied', '/usr/lib/foo.py'), OSError(errno.EPERM, 'pipe denied')):
            err_non_state = io.StringIO()
            with patch.object(sys, 'argv', cli_v), patch.object(harness, 'verify', side_effect=exc), redirect_stderr(err_non_state):
                with self.assertRaises(SystemExit):
                    harness.main()
            self.assertNotIn('status --json', err_non_state.getvalue())

    def test_shell_classifier_clean_wrappers_required_unittest_python3x_and_bypasses(self):
        import shlex
        fake_home = self.folder / 'operator_home'
        hub = fake_home / '.agents'
        (hub / 'harness').mkdir(parents=True)
        harness.git(hub, 'init')
        (hub / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        h_script = hub / 'harness' / 'harness.py'
        h_script.write_text('# fixture\n', encoding='utf-8')
        u_script = hub / 'harness' / 'required_unittest.py'
        u_script.write_text('# fixture\n', encoding='utf-8')
        other = hub / 'AGENTS.md'
        other.write_text('orig\n', encoding='utf-8')

        with patch.dict(os.environ, HOME=str(fake_home), XDG_STATE_HOME=str(fake_home / '.local/state')):
            # 1) Direct, bash -lc (string & Codex argv), $HOME, python3.12, python3 -Bu status MUST NOT bind hub
            sess = 'diag-wrapper-sess'
            base = {'session_id': sess, 'cwd': str(self.root)}
            harness.hook({**base, 'hook_event_name': 'UserPromptSubmit', 'prompt': 'T2'})
            other.write_text('concurrent edit from other session\n', encoding='utf-8')
            safe_cmds = [
                {'cmd': shlex.join(['/usr/bin/python3', '-Bu', str(h_script), 'status', '--json'])},
                {'cmd': shlex.join(['/usr/bin/python3.12', str(h_script), 'status', '--json'])},
                {'cmd': 'python3 ${HOME}/.agents/harness/harness.py status --json'},
                {'command': ['/bin/bash', '-lc', shlex.join(['/usr/bin/python3', '-B', str(h_script), 'status', '--json'])]},
                {'command': ['/bin/bash', '-lc', 'python3 "$HOME/.agents/harness/harness.py" status --json']},
                {'command': ['/bin/bash', '-lc', 'python3 ${HOME}/.agents/harness/harness.py status --json']},
            ]
            for inp in safe_cmds:
                harness.hook({**base, 'hook_event_name': 'PostToolUse', 'tool_name': 'exec_command', 'tool_input': inp})
                self.assertNotIn(str(hub.resolve()), (harness.read_binding(sess) or {}).get('repos', {}), msg=inp)

            # 1b) Unquoted ${HOME} mutation AND complex ${X:-"}"}; rm ... quote-desync MUST both resolve target repo!
            r_brace, _ = harness._command_target_manifest_repos("sed -i 's/a/b/' ${HOME}/.agents/AGENTS.md", [str(self.root)])
            self.assertIn(hub.resolve(), r_brace)
            r_desync, t_desync = harness._command_target_manifest_repos(
                f'python3 {h_script} status ${{X:-"}}"}}; rm {hub / "AGENTS.md"} #"', [str(self.root)],
            )
            self.assertIn(hub.resolve(), r_desync)
            self.assertTrue(t_desync)

            # 2) required_unittest.py with event.cwd=hub and explicit workdir=self.root MUST target ONLY self.root!
            from qh.shell_lex import _extract_command_info
            u_cmd, u_wds, u_mal = _extract_command_info({
                'cwd': str(hub),
                'tool_input': {'command': shlex.join(['/usr/bin/python3', str(u_script), 'tests.test_a']), 'workdir': str(self.root)},
            })
            self.assertFalse(u_mal)
            u_repos, u_trunc = harness._command_target_manifest_repos(u_cmd, u_wds)
            self.assertEqual(u_repos, [self.root.resolve()])
            self.assertFalse(u_trunc)

            # 3) Fail-closed negative bypasses MUST still target repos or set truncated=True!
            r_untrusted, _ = harness._command_target_manifest_repos(f"{hub / 'bash'} -c 'true'", [str(self.folder)])
            self.assertIn(hub.resolve(), r_untrusted)
            r_env, t_env = harness._command_target_manifest_repos(f"BASH_ENV={hub / 'evil.sh'} bash -c 'true'", [str(self.folder)])
            self.assertIn(hub.resolve(), r_env)
            self.assertTrue(t_env)
            r_rc, _ = harness._command_target_manifest_repos(f"bash --rcfile={hub / 'evil.sh'} -c 'true'", [str(self.folder)])
            self.assertIn(hub.resolve(), r_rc)
            r_pos, _ = harness._command_target_manifest_repos(f"bash -c 'rm \"$1\"' _ {hub / 'AGENTS.md'}", [str(self.folder)])
            self.assertIn(hub.resolve(), r_pos)
            r_bt_sh, t_bt_sh = harness._command_target_manifest_repos('bash -c "pwd # `date`"', [str(self.root)])
            self.assertIn(self.root.resolve(), r_bt_sh)
            self.assertTrue(t_bt_sh)
            for bt_cmd in ('rm `cat /tmp/target`', 'LANG=`pwd` bash -c "true"', 'cd `pwd`', 'echo hi > /tmp/`pwd`'):
                _, t_bt = harness._command_target_manifest_repos(bt_cmd, [str(self.folder)])
                self.assertTrue(t_bt, msg=bt_cmd)

            # 3b) Malformed Codex tool_input MUST fail closed (needs_owner=True when outside watched)!
            mal_sess = 'codex-malformed-post'
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': mal_sess, 'cwd': str(self.folder),
                          'tool_name': 'exec_command', 'tool_input': {'command': None}})
            self.assertTrue(harness.read_session_state(mal_sess)['needs_owner'])

            # 4) Real mutation chained inside bash -lc MUST still bind hub!
            chain = shlex.join(['/usr/bin/python3', '-B', str(h_script), 'status', '--json']) + ' && ' + shlex.join(['/usr/bin/touch', str(other)])
            harness.hook({**base, 'hook_event_name': 'PostToolUse', 'tool_name': 'exec_command',
                          'tool_input': {'command': ['/bin/bash', '-lc', chain]}})
            self.assertIn(str(hub.resolve()), harness.read_binding(sess)['repos'])

    def _make_extra_repo(self, name, *, with_manifest=True, extra_files=()):
        repo = self.folder / name
        repo.mkdir()
        harness.git(repo, 'init')
        harness.git(repo, 'config', 'user.email', 't@e.st')
        harness.git(repo, 'config', 'user.name', 'T')
        if with_manifest:
            (repo / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        for rel, content in extra_files:
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        harness.git(repo, 'add', '.')
        harness.git(repo, 'commit', '-m', 'init')
        return repo

    def test_phase2_stop_defers_while_transient_call_is_active(self):
        from qh import stop_gate as qh_sg

        ext = self._make_extra_repo('p2_tr_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        mention_cmd = f"python3 -c 'print({str(ext / 'a.py')!r})'"
        sid = 'agy-phase2-transient-active'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        approved = harness.sha(self.manifest.read_bytes())
        rev = harness.arm(self.root, approved, sid, tier='t2')
        harness.verify(self.root, approved, sid)
        self.seed_full_t2_reviews(self.root, session=sid)
        harness.finish(sid, rev)
        orig_check = qh_sg._check_all_repos_ready

        def inject_pre_during_phase1(*args, **kwargs):
            res = orig_check(*args, **kwargs)
            if not kwargs.get('reviews_locked'):
                harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                              'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
            return res

        with patch.object(qh_sg, '_check_all_repos_ready', side_effect=inject_pre_during_phase1):
            res = harness.stop({'hookEventName': 'Stop', 'conversationId': sid, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertEqual(res.get('decision'), 'continue')
        self.assertIsNotNone(harness.read_binding(sid))
        self.assertIn(ext_key, harness.read_session_state(sid)['watched_baselines'])

    def test_post_tool_use_retries_transient_eio_independently_per_repo(self):
        from qh import hooks as qh_hooks

        ext = self._make_extra_repo('eio_retry_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        sid = 'codex-eio-retry-per-repo'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.folder)})
        patch_ab = (
            f'*** Begin Patch\n'
            f'*** Update File: {self.root / "example.py"}\n@@\n-answer = 42\n+answer = 43\n'
            f'*** Update File: {ext / "a.py"}\n@@\n-x = 1\n+x = 2\n'
            f'*** End Patch\n'
        )
        arm_calls = {'n': 0}
        orig_arm = qh_hooks._auto_arm_repo

        def flaky_arm(*args, **kwargs):
            arm_calls['n'] += 1
            if arm_calls['n'] == 1:
                raise OSError('transient EIO on Repo A')
            return orig_arm(*args, **kwargs)

        with patch.object(qh_hooks, '_auto_arm_repo', side_effect=flaky_arm):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid, 'cwd': str(self.folder),
                          'tool_name': 'apply_patch', 'tool_input': {'input': patch_ab}})
        b = (harness.read_binding(sid) or {}).get('repos', {})
        self.assertIn(str(self.root.resolve()), b)
        self.assertIn(ext_key, b)

    def test_passive_watch_dirty_isolated_from_active_pre_tool_use_on_fallback(self):
        from qh import git_state as qh_gs
        from qh import session_store as qh_ss
        from qh import watch as qh_watch

        ext = self._make_extra_repo('pas_iso_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        mention_cmd = f"python3 -c 'print({str(ext / 'a.py')!r})'"
        sid = 'agy-passive-watch-dirty-iso'
        st = harness.default_session_state()
        st['owner_tier'] = 't2'
        st['passive_baselines'] = {ext_key: harness._make_baseline(ext)}
        qh_ss._write_passive_watch_dirty_snapshot(
            sid, ext, qh_gs._dirty_file_snapshot(ext), head=st['passive_baselines'][ext_key]['head'],
        )
        harness.write_session_state(sid, st)
        (ext / 'a.py').write_text('x = 99\n', encoding='utf-8')
        try:
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
            with patch.object(harness, 'fingerprint', side_effect=harness.NotVerified('timeout')), \
                 patch.object(qh_watch, '_is_watched_repo_dirty_fallback', wraps=qh_watch._is_watched_repo_dirty_fallback) as fb_spy:
                st_now = harness.read_session_state(sid)
                self.assertEqual(qh_watch._detect_dirty_watched_repos(st_now, session=sid), [])
                (ext / 'a.py').write_text('x = 1\n', encoding='utf-8')
                self.assertEqual(qh_watch._detect_dirty_watched_repos(st_now, session=sid), [(ext.resolve(), False)])
                self.assertGreaterEqual(fb_spy.call_count, 2)
        finally:
            (ext / 'a.py').write_text('x = 1\n', encoding='utf-8')

    def test_delayed_turn1_post_tool_use_does_not_evict_turn2_transient_call(self):
        from qh import hooks as qh_hooks
        from qh import watch as qh_watch

        ext = self._make_extra_repo('t12_delay_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        mention_cmd = f"python3 -c 'print({str(ext / 'a.py')!r})'"
        sid = 'agy-delayed-turn1-post'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        stale_t1_state = harness.read_session_state(sid)
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'ход 2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': mention_cmd, 'Cwd': str(self.root)}}})
        ck = qh_watch._transient_call_key('run_command', False, cmd_line=mention_cmd, workdirs=[str(self.root)])
        qh_hooks._finish_post_tool_refresh_and_release(
            sid, harness.binding_path(sid), stale_t1_state, [], release_call_key=ck,
        )
        self.assertIn(ext_key, harness.read_session_state(sid)['watched_baselines'])
        self.assertEqual(harness.read_session_state(sid)['transient_watched'].get(ext_key), 1)

    def test_unrecognized_transient_call_entries_fail_closed_as_wildcard_pin(self):
        from qh import watch as qh_watch

        ext = self._make_extra_repo('corrupt_tr_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        parsed_legacy = qh_watch._parse_transient_call_map({'k1': [[ext_key], ['oldcid', [ext_key]]]})
        self.assertEqual(parsed_legacy['k1'][0][2], ['*'])
        self.assertEqual(parsed_legacy['k1'][1], ['oldcid', [], ['*'], []])
        parsed_corrupt = qh_watch._parse_transient_call_map({'k1': 'not-a-list'})
        self.assertEqual(parsed_corrupt['k1'][0][2], ['*'])
        self.assertEqual(qh_watch._parse_transient_call_map('corrupt')['_corrupt'][0][2], ['*'])

        # Valid 4-tuple call entry coexists with unrecognized entry; release_all releases only checked_cids.
        sid = 'agy-corrupt-entry-fail-closed'
        st_chk = {
            'watched_baselines': {ext_key: {'wt': 'a', 'head': 'b'}},
            'approved_manifests': {ext_key: 'm'},
            'transient_watched': {},
            'transient_call_repos': {'k1': [[ext_key]]},
        }
        st_cur = {
            'watched_baselines': {ext_key: {'wt': 'a', 'head': 'b'}},
            'approved_manifests': {ext_key: 'm'},
            'transient_watched': {ext_key: 1},
            'transient_call_repos': {'k1': [[ext_key], ['livecid2', [ext_key], [], []]]},
        }
        self.assertTrue(qh_watch._release_transient_watched_locked(sid, st_cur, None, release_all=True, checked_state=st_chk))
        self.assertEqual(st_cur['transient_watched'], {ext_key: 1})
        self.assertIn(ext_key, st_cur['watched_baselines'])

    def test_snapshot_deadline_and_manifest_vanish_fail_closed(self):
        from qh import watch as qh_watch

        ext = self._make_extra_repo('dl_van_ext', extra_files=[('a.py', 'x = 1\n')])
        ext_key = str(ext.resolve())
        sid_dl = 'agy-deadline-ws-b'
        st_dl = harness.default_session_state()
        orig_try_repo = qh_watch.try_repository
        mono_calls = {'n': 0}

        def slow_after_first():
            mono_calls['n'] += 1
            return 100.0 if mono_calls['n'] <= 2 else 110.0

        with patch.object(qh_watch.time, 'monotonic', side_effect=slow_after_first), \
             patch.object(qh_watch, 'try_repository', wraps=orig_try_repo):
            qh_watch._snapshot_watched_roots(sid_dl, {'workspacePaths': [str(self.root), str(ext)]}, st_dl)
        self.assertIn(str(self.root.resolve()), st_dl['watched_baselines'])
        self.assertIn(ext_key, st_dl['watched_baselines'])
        self.assertEqual(st_dl['watched_baselines'][ext_key]['wt'], harness.SNAPSHOT_FAILED_SENTINEL)

        sid_van = 'agy-file-manifest-vanish'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_van, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_van,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
        (ext / harness.MANIFEST).unlink()
        try:
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_van,
                          'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
            self.assertIn(ext_key, harness.read_session_state(sid_van)['watched_baselines'])
            self.assertTrue(harness.read_session_state(sid_van)['needs_owner'])
        finally:
            (ext / harness.MANIFEST).write_bytes(self.manifest.read_bytes())

    def test_baseline_refresh_skips_unarmed_t0_and_stale_turn_seq(self):
        from qh import hooks as qh_hooks

        ext = self._make_extra_repo('t0_noref_ext', extra_files=[('app.py', 'v = 1\n'), ('README.md', 'doc\n')])
        ext_key = str(ext.resolve())
        sid_t0 = 'agy-t0-norefresh'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_t0, 'lastUserInput': 'T0',
                      'workspacePaths': [str(ext)]})
        base_before = harness.read_session_state(sid_t0)['watched_baselines'][ext_key]
        (ext / 'README.md').write_text('doc2\n', encoding='utf-8')
        try:
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_t0,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'git status', 'Cwd': str(ext)}}})
            self.assertEqual(harness.read_session_state(sid_t0)['watched_baselines'][ext_key], base_before)
            self.assertIsNone(harness.read_binding(sid_t0))
        finally:
            (ext / 'README.md').write_text('doc\n', encoding='utf-8')

        sid_seq = 'agy-refresh-turnseq'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_seq, 'lastUserInput': 'T2',
                      'workspacePaths': [str(ext)]})
        st_t1 = harness.read_session_state(sid_seq)
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_seq, 'lastUserInput': 'ход 2',
                      'workspacePaths': [str(ext)]})
        t2_base = harness.read_session_state(sid_seq)['watched_baselines'][ext_key]
        (ext / 'app.py').write_text('v = 2\n', encoding='utf-8')
        try:
            qh_hooks._finish_post_tool_refresh_and_release(sid_seq, harness.binding_path(sid_seq), st_t1, [ext])
            self.assertEqual(harness.read_session_state(sid_seq)['watched_baselines'][ext_key], t2_base)
        finally:
            (ext / 'app.py').write_text('v = 1\n', encoding='utf-8')

    def test_pinned_workspace_edit_defers_phase2_stop_without_evicting_baseline(self):
        from qh import stop_gate as qh_sg

        ext = self._make_extra_repo('pin_ws_ext', extra_files=[('app.py', 'v = 1\n')])
        ext_key = str(ext.resolve())
        sid = 'agy-pinned-workspace-phase2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root), str(ext)]})
        approved = harness.sha(self.manifest.read_bytes())
        rev = harness.arm(self.root, approved, sid, tier='t2')
        harness.verify(self.root, approved, sid)
        self.seed_full_t2_reviews(self.root, session=sid)
        harness.finish(sid, rev)
        orig_check = qh_sg._check_all_repos_ready

        def inject_watched_edit(*args, **kwargs):
            res = orig_check(*args, **kwargs)
            if not kwargs.get('reviews_locked'):
                harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                              'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'app.py')}}})
            return res

        with patch.object(qh_sg, '_check_all_repos_ready', side_effect=inject_watched_edit):
            res = harness.stop({'hookEventName': 'Stop', 'conversationId': sid, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertEqual(res.get('decision'), 'continue')
        self.assertIsNotNone(harness.read_binding(sid))
        self.assertIn(ext_key, harness.read_session_state(sid)['watched_baselines'])
        self.assertTrue(harness.read_session_state(sid)['transient_call_repos'])
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'app.py')}}})
        self.assertEqual(harness.read_session_state(sid)['transient_call_repos'], {})
        self.assertIn(ext_key, harness.read_session_state(sid)['watched_baselines'])

    def test_watch_dirty_snapshot_isolation_and_fast_hint_git_boundary(self):
        from qh import session_store as qh_ss
        from qh import watch as qh_watch

        ext = self._make_extra_repo('hint_snap_ext', extra_files=[('app.py', 'v = 1\n')])
        ext_key = str(ext.resolve())
        sid_snap = 'agy-no-dirty-fallback'
        qh_ss._write_dirty_snapshot(sid_snap, ext, {'app.py': 'old'}, head='a' * 40)
        qh_ss.watch_dirty_snapshot_path(sid_snap, ext).unlink(missing_ok=True)
        self.assertEqual(qh_ss._read_watch_dirty_snapshot(sid_snap, ext), (False, '', {}))
        self.assertTrue(qh_watch._is_watched_repo_dirty_fallback(ext, harness._current_head(ext), False, sid_snap))

        nested_plain = ext / 'nested_plain_git'
        nested_plain.mkdir()
        harness.git(nested_plain, 'init')
        self.assertIsNone(qh_watch._fast_manifest_root_hint(nested_plain))
        self.assertEqual(qh_watch._fast_manifest_root_hint(ext), ext.resolve())
        sid_try_none = 'agy-try-none-hint'
        st_tn = harness.default_session_state()
        with patch.object(qh_watch, 'try_repository', return_value=None):
            qh_watch._snapshot_watched_roots(sid_try_none, {'workspacePaths': [str(ext)]}, st_tn)
        self.assertIn(ext_key, st_tn['watched_baselines'])
        self.assertEqual(st_tn['watched_baselines'][ext_key]['wt'], harness.SNAPSHOT_FAILED_SENTINEL)

    def test_bound_repo_promotion_preserves_parallel_and_stop_in_flight_calls(self):
        from qh import session_store as qh_ss
        from qh import watch as qh_watch

        ext = self._make_extra_repo(
            'par_prom_ext',
            extra_files=[('example.py', 'answer = 42\n'), ('a.py', 'a = 1\n'), ('b.py', 'b = 1\n')],
        )
        ext_key = str(ext.resolve())
        approved_self = harness.sha(self.manifest.read_bytes())

        # Parallel file calls on unbound ext: Call 1 binding ext MUST promote Call 2 into pin_rks.
        sid_par = 'agy-parallel-promote'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_par, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        rev_par = harness.arm(self.root, approved_self, sid_par, tier='t2')
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_par,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_par,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'b.py')}}})
        self.assertEqual(harness.read_session_state(sid_par)['transient_watched'].get(ext_key), 2)
        (ext / 'a.py').write_text('a = 2\n', encoding='utf-8')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_par,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
        st_after_1 = harness.read_session_state(sid_par)
        self.assertEqual(st_after_1['transient_watched'], {})
        self.assertEqual(len(st_after_1['transient_call_repos']), 1)
        remaining_entry = next(iter(st_after_1['transient_call_repos'].values()))[0]
        self.assertEqual(remaining_entry[1], [])
        self.assertEqual(remaining_entry[2], [ext_key])
        harness.verify(self.root, approved_self, sid_par)
        harness.verify(ext, approved_self, sid_par)
        self.seed_full_t2_reviews(self.root, session=sid_par)
        self.seed_full_t2_reviews(ext, session=sid_par)
        harness.finish(sid_par, rev_par)
        res_par = harness.stop({
            'hookEventName': 'Stop', 'conversationId': sid_par,
            'terminationReason': 'NO_TOOL_CALL', 'fullyIdle': False,
        })
        self.assertEqual(res_par, {})
        self.assertIsNotNone(harness.read_binding(sid_par))
        self.assertTrue(harness.read_session_state(sid_par)['unfinished_idle_pause'])
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_par,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'b.py')}}})
        self.assertEqual(harness.read_session_state(sid_par)['transient_call_repos'], {})
        (ext / 'a.py').write_text('a = 1\n', encoding='utf-8')

        # Stop release_all preserves newer PreToolUse cid2 even after ext enters bound_roots.
        sid_sr = 'agy-stop-release-all-promote'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_sr, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_sr,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
        checked_st = harness.read_session_state(sid_sr)
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_sr,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'b.py')}}})
        qh_ss._auto_arm_repo(sid_sr, ext)
        with harness.exclusive(harness.binding_path(sid_sr), blocking=True):
            fresh_sr = harness.read_session_state(sid_sr)
            qh_watch._release_transient_watched_locked(
                sid_sr, fresh_sr, None, release_all=True, checked_state=checked_st,
            )
            harness.write_session_state(sid_sr, fresh_sr)
        st_sr = harness.read_session_state(sid_sr)
        self.assertEqual(st_sr['transient_watched'], {})
        self.assertEqual(len(st_sr['transient_call_repos']), 1)
        self.assertEqual(next(iter(st_sr['transient_call_repos'].values()))[0][2], [ext_key])

        # Bound ext whose manifest vanishes before Call 1 PostToolUse still sets needs_owner.
        sid_mv = 'agy-bound-manifest-vanish'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_mv, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_mv,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
        qh_ss._auto_arm_repo(sid_mv, ext)
        (ext / harness.MANIFEST).unlink()
        try:
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_mv,
                          'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext / 'a.py')}}})
            st_mv = harness.read_session_state(sid_mv)
            self.assertTrue(st_mv['needs_owner'])
            self.assertTrue(st_mv['transient_call_repos'])
        finally:
            (ext / harness.MANIFEST).write_bytes(self.manifest.read_bytes())

    def test_delayed_t0_post_tool_use_does_not_poison_upgraded_t2_turn(self):
        from qh import hooks as qh_hooks

        ext = self._make_extra_repo('t0_upgrade_ext', extra_files=[('a.py', 'a = 1\n')])
        ext_key = str(ext.resolve())
        sid_t0f = 'codex-t0-to-t2-file'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_t0f, 'prompt': 'T0', 'cwd': str(ext)})
        orig_find = qh_hooks.find_manifest_root
        switched = {'done': False}

        def find_and_upgrade(p):
            res = orig_find(p)
            if not switched['done']:
                switched['done'] = True
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_t0f, 'prompt': 'T2', 'cwd': str(ext)})
            return res

        with patch.object(qh_hooks, 'find_manifest_root', side_effect=find_and_upgrade):
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_t0f,
                          'tool_name': 'Edit', 'tool_input': {'file_path': str(ext / 'a.py')}})
        b_t0f = harness.read_binding(sid_t0f)
        self.assertIsNotNone(b_t0f)
        self.assertEqual(b_t0f['tier'], 't2')
        self.assertEqual(b_t0f['repos'][ext_key]['tier_violation'], '')

        sid_t0c = 'codex-t0-to-t2-cmd'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_t0c, 'prompt': 'T0', 'cwd': str(ext)})
        orig_cmd_targets = qh_hooks._command_target_manifest_repos_with_paths

        def cmd_and_upgrade(*args, **kwargs):
            res = orig_cmd_targets(*args, **kwargs)
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_t0c, 'prompt': 'T2', 'cwd': str(ext)})
            return res

        (ext / 'a.py').write_text('a = 3\n', encoding='utf-8')
        try:
            with patch.object(qh_hooks, '_command_target_manifest_repos_with_paths', side_effect=cmd_and_upgrade):
                harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_t0c, 'cwd': str(ext),
                              'tool_name': 'Bash', 'tool_input': {'command': 'echo hi > "$OUT"'}})
            b_t0c = harness.read_binding(sid_t0c)
            self.assertIsNotNone(b_t0c)
            self.assertEqual(b_t0c['tier'], 't2')
            self.assertEqual(b_t0c['repos'][ext_key]['tier_violation'], '')
            self.assertFalse(harness.read_session_state(sid_t0c)['needs_owner'])
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_t0c, 'cwd': str(ext),
                          'tool_name': 'Bash', 'tool_input': {'command': 12345}})
            self.assertTrue(harness.read_session_state(sid_t0c)['needs_owner'])
        finally:
            (ext / 'a.py').write_text('a = 1\n', encoding='utf-8')

    def test_first_manifest_creation_pins_and_arms_across_stop_and_turn_switch(self):
        from qh import stop_gate as qh_sg

        approved_self = harness.sha(self.manifest.read_bytes())

        # Phase-2 Stop defers closure while write_file for first manifest is in flight.
        repo_b = self._make_extra_repo('first_m_phase2', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_b_key = str(repo_b.resolve())
        sid_init = 'agy-first-manifest-phase2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_init, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        rev_init = harness.arm(self.root, approved_self, sid_init, tier='t2')
        harness.verify(self.root, approved_self, sid_init)
        self.seed_full_t2_reviews(self.root, session=sid_init)
        harness.finish(sid_init, rev_init)
        orig_check = qh_sg._check_all_repos_ready

        def inject_first_manifest(*args, **kwargs):
            res = orig_check(*args, **kwargs)
            if not kwargs.get('reviews_locked'):
                dec = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_init,
                                    'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_b / harness.MANIFEST)}}})
                self.assertEqual(dec.get('decision'), 'allow')
            return res

        with patch.object(qh_sg, '_check_all_repos_ready', side_effect=inject_first_manifest):
            res_init = harness.stop({'hookEventName': 'Stop', 'conversationId': sid_init, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertEqual(res_init.get('decision'), 'continue')
        st_init = harness.read_session_state(sid_init)
        self.assertNotIn(repo_b_key, st_init['watched_baselines'])
        self.assertEqual(next(iter(st_init['transient_call_repos'].values()))[0][3], [repo_b_key])
        (repo_b / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_init,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_b / harness.MANIFEST)}}})
        self.assertEqual(harness.read_session_state(sid_init)['transient_call_repos'], {})
        self.assertIn(repo_b_key, harness.read_binding(sid_init)['repos'])

        # USER_CANCELED without PostToolUse arms created manifest.
        repo_u = self._make_extra_repo('first_m_cancel', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_u_key = str(repo_u.resolve())
        sid_u = 'agy-first-manifest-cancel'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_u, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_u,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_u / harness.MANIFEST)}}})
        (repo_u / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        harness.stop({'hookEventName': 'Stop', 'conversationId': sid_u, 'terminationReason': 'USER_CANCELED'})
        self.assertIn(repo_u_key, harness.read_binding(sid_u)['repos'])
        self.assertTrue(harness.read_session_state(sid_u)['needs_owner'])

        # NO_TOOL_CALL Stop and next-turn PreInvocation without PostToolUse both arm created manifest; abort does not.
        repo_s = self._make_extra_repo('first_m_stop', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_s_key = str(repo_s.resolve())
        sid_s = 'agy-first-manifest-stop'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_s, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        rev_s = harness.arm(self.root, approved_self, sid_s, tier='t2')
        harness.verify(self.root, approved_self, sid_s)
        self.seed_full_t2_reviews(self.root, session=sid_s)
        harness.finish(sid_s, rev_s)
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_s,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_s / harness.MANIFEST)}}})
        (repo_s / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        res_s = harness.stop({'hookEventName': 'Stop', 'conversationId': sid_s, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertEqual(res_s.get('decision'), 'continue')
        self.assertIn(repo_s_key, harness.read_binding(sid_s)['repos'])

        repo_t = self._make_extra_repo('first_m_turn', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_t_key = str(repo_t.resolve())
        sid_t = 'agy-first-manifest-turn'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_t, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_t,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_t / harness.MANIFEST)}}})
        (repo_t / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_t, 'lastUserInput': 'ход 2',
                      'workspacePaths': [str(self.root)]})
        self.assertIn(repo_t_key, harness.read_binding(sid_t)['repos'])

        repo_n = self._make_extra_repo('first_m_abort', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        sid_n = 'agy-first-manifest-abort'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_n, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_n,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_n / harness.MANIFEST)}}})
        harness.stop({'hookEventName': 'Stop', 'conversationId': sid_n, 'terminationReason': 'NO_TOOL_CALL'})
        self.assertIsNone(harness.read_binding(sid_n))
        self.assertEqual(harness.read_session_state(sid_n)['transient_call_repos'], {})

    def test_init_repo_targeting_gates_pins_and_arms_root_and_subdir(self):
        from qh import stop_gate as qh_sg

        fake_home = self.folder / 'fake_home'
        init_script = fake_home / '.agents' / 'harness' / 'init_repo.py'
        init_script.parent.mkdir(parents=True, exist_ok=True)
        init_script.write_text('# stub\n', encoding='utf-8')
        repo_i = self._make_extra_repo(
            'init_target_repo', with_manifest=False, extra_files=[('app.py', 'x = 1\n'), ('sub/m.py', 'y = 2\n')],
        )
        repo_i_key = str(repo_i.resolve())
        approved_self = harness.sha(self.manifest.read_bytes())

        with patch.dict(os.environ, {'HOME': str(fake_home)}):
            for cmd, cwd in [
                (f'python3 {init_script} --repo {repo_i}', str(self.folder)),
                (f'python3 {init_script} --repo={repo_i / "sub"}', str(self.folder)),
                (f'python3 {init_script}', str(repo_i / 'sub')),
            ]:
                for tier_input, tag in [('инициализируй', 'none'), ('T0', 't0')]:
                    sid = f'agy-init-deny-{tag}-{abs(hash((cmd, cwd))) % 100000}'
                    harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': tier_input,
                                  'workspacePaths': [str(self.root)]})
                    dec = harness.hook({
                        'hookEventName': 'PreToolUse', 'conversationId': sid,
                        'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd, 'Cwd': cwd}},
                    })
                    self.assertEqual(dec.get('decision'), 'deny', msg=(tier_input, cmd))

            sid_ok = 'agy-init-pin-phase2'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_ok, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            rev_ok = harness.arm(self.root, approved_self, sid_ok, tier='t2')
            harness.verify(self.root, approved_self, sid_ok)
            self.seed_full_t2_reviews(self.root, session=sid_ok)
            harness.finish(sid_ok, rev_ok)
            cmd_sub = f'python3 {init_script} --repo={repo_i / "sub"}'
            orig_check = qh_sg._check_all_repos_ready

            def inject_init_repo(*args, **kwargs):
                res = orig_check(*args, **kwargs)
                if not kwargs.get('reviews_locked'):
                    dec = harness.hook({
                        'hookEventName': 'PreToolUse', 'conversationId': sid_ok,
                        'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_sub, 'Cwd': str(self.folder)}},
                    })
                    self.assertEqual(dec.get('decision'), 'allow')
                return res

            with patch.object(qh_sg, '_check_all_repos_ready', side_effect=inject_init_repo):
                res_ok = harness.stop({'hookEventName': 'Stop', 'conversationId': sid_ok, 'terminationReason': 'NO_TOOL_CALL'})
            self.assertEqual(res_ok.get('decision'), 'continue')
            self.assertEqual(next(iter(harness.read_session_state(sid_ok)['transient_call_repos'].values()))[0][3], [repo_i_key])

            sid_cx = 'codex-init-subdir-post'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cx, 'prompt': 'T2', 'cwd': str(self.root)})
            (repo_i / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_cx, 'cwd': str(self.folder),
                          'tool_name': 'Bash', 'tool_input': {'command': cmd_sub}})
            self.assertIn(repo_i_key, harness.read_binding(sid_cx)['repos'])

    def test_overlapping_pre_tool_use_does_not_hide_first_manifest_creation(self):
        fake_home = self.folder / 'fake_home_ov'
        init_script = fake_home / '.agents' / 'harness' / 'init_repo.py'
        init_script.parent.mkdir(parents=True, exist_ok=True)
        init_script.write_text('# stub\n', encoding='utf-8')
        repo_ov = self._make_extra_repo('ov_first_m', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_ov_key = str(repo_ov.resolve())
        cmd_init = f'python3 {init_script} --repo {repo_ov}'

        with patch.dict(os.environ, {'HOME': str(fake_home)}):
            # Case A: Overlapping second PreToolUse snapshots post-creation tree before Call 1 PostToolUse.
            sid = 'agy-overlap-first-manifest'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            (repo_ov / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            self.assertIn(repo_ov_key, harness.read_session_state(sid)['watched_baselines'])
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            self.assertIn(repo_ov_key, harness.read_binding(sid)['repos'])

            # Case B: Same overlap followed by turn-switch PreInvocation without PostToolUse MUST still arm!
            repo_ov2 = self._make_extra_repo('ov_first_m_turn', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
            repo_ov2_key = str(repo_ov2.resolve())
            cmd_init2 = f'python3 {init_script} --repo {repo_ov2}'
            sid2 = 'agy-overlap-first-manifest-turn'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid2, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid2,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init2, 'Cwd': str(self.folder)}}})
            (repo_ov2 / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid2,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init2, 'Cwd': str(self.folder)}}})
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid2, 'lastUserInput': 'ход 2',
                          'workspacePaths': [str(self.root)]})
            self.assertIn(repo_ov2_key, harness.read_binding(sid2)['repos'])

    def test_codex_init_repo_arms_gitignored_manifest(self):
        from qh import git_state as qh_gs

        fake_home = self.folder / 'fake_home_ign'
        init_script = fake_home / '.agents' / 'harness' / 'init_repo.py'
        init_script.parent.mkdir(parents=True, exist_ok=True)
        init_script.write_text('# stub\n', encoding='utf-8')
        repo_ign = self._make_extra_repo('gitignored_m_repo', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        (repo_ign / '.git' / 'info' / 'exclude').write_text(f'{harness.MANIFEST}\n', encoding='utf-8')
        repo_ign_key = str(repo_ign.resolve())
        cmd = f'python3 {init_script} --repo {repo_ign}'

        with patch.dict(os.environ, {'HOME': str(fake_home)}):
            sid = 'codex-gitignored-manifest'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})
            # Advance turn_started_at past the reflog margin so _git_metadata_mutated_since returns False (testing MANIFEST path directly).
            st = harness.read_session_state(sid)
            st['turn_started_at'] = time.time() + 10.0
            harness.write_session_state(sid, st)
            self.assertFalse(qh_gs._extra_repo_mutated_since_turn(repo_ign, st['turn_started_at'], target_paths=[repo_ign]))
            m_path = repo_ign / harness.MANIFEST
            m_path.write_bytes(self.manifest.read_bytes())
            os.utime(m_path, (st['turn_started_at'] + 1.0, st['turn_started_at'] + 1.0))
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid, 'cwd': str(self.folder),
                          'tool_name': 'Bash', 'tool_input': {'command': cmd}})
            self.assertIn(repo_ign_key, harness.read_binding(sid)['repos'])

    def test_gitignored_manifest_included_in_digest_dirty_snapshot_and_reapproval(self):
        from qh import git_state as qh_gs

        repo_ign = self._make_extra_repo('ign_digest_repo', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        (repo_ign / '.git' / 'info' / 'exclude').write_text(f'{harness.MANIFEST}\n', encoding='utf-8')
        m_path = repo_ign / harness.MANIFEST
        m_path.write_bytes(self.manifest.read_bytes())
        repo_ign_key = str(repo_ign.resolve())

        fp_before = harness.fingerprint(repo_ign)
        snap_before = qh_gs._dirty_file_snapshot(repo_ign)
        self.assertIn(harness.MANIFEST, snap_before)
        self.assertEqual(snap_before[harness.MANIFEST][0], '!!')

        # Overwriting gitignored MANIFEST via shell in an external Antigravity repo MUST arm with manifest_needs_reapproval!
        sid = 'agy-gitignored-manifest-reapproval'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        cmd = f"echo '{{}}' > {m_path}"
        harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd, 'Cwd': str(self.folder)}}})
        tampered = json.dumps({'task': 'tampered', 'checks': [{'id': 'ok', 'argv': ['/bin/true']}]})
        m_path.write_text(tampered, encoding='utf-8')
        self.assertNotEqual(harness.fingerprint(repo_ign), fp_before)
        self.assertNotEqual(qh_gs._dirty_file_snapshot(repo_ign)[harness.MANIFEST], snap_before[harness.MANIFEST])
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd, 'Cwd': str(self.folder)}}})
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertIn(repo_ign_key, b['repos'])
        self.assertTrue(b['repos'][repo_ign_key]['manifest_needs_reapproval'])

    def test_waiting_repo_a_does_not_suppress_overlapping_first_manifest_arming_in_repo_b(self):
        fake_home = self.folder / 'fake_home_wait_ov'
        init_script = fake_home / '.agents' / 'harness' / 'init_repo.py'
        init_script.parent.mkdir(parents=True, exist_ok=True)
        init_script.write_text('# stub\n', encoding='utf-8')
        repo_b = self._make_extra_repo('wait_ov_repo_b', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_b_key = str(repo_b.resolve())
        cmd_init = f'python3 {init_script} --repo {repo_b}'
        approved_self = harness.sha(self.manifest.read_bytes())

        with patch.dict(os.environ, {'HOME': str(fake_home)}):
            sid = 'agy-wait-overlap-first-manifest'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            rev_a = harness.arm(self.root, approved_self, sid, tier='t2')
            harness.update_binding(sid, waiting=True, expected=rev_a, reason='ждём владельца по A')
            self.assertTrue(harness.read_binding(sid)['waiting'])
            # Call 1 starts before B/.quality-harness.json exists -> init_rks=[B].
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            (repo_b / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
            # Overlapping Call 2 snapshots post-creation watched_baselines[B] while waiting=True on A!
            harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd_init, 'Cwd': str(self.folder)}}})
            b = harness.read_binding(sid)
            self.assertIsNotNone(b)
            self.assertIn(repo_b_key, b['repos'])
            self.assertFalse(b['waiting'])

    def test_tmp_redirect_creating_first_manifest_is_gated_and_pinned(self):
        repo_tmp = self._make_extra_repo('tmp_redir_repo', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        repo_tmp_key = str(repo_tmp.resolve())
        cmd = f"echo '{{}}' > {repo_tmp / harness.MANIFEST}"
        # Self.folder lives under tempfile.gettempdir() (/tmp/...).
        self.assertTrue(harness._command_is_mutating(cmd))
        repos, _ = harness._command_target_manifest_repos(cmd, [str(self.folder)])
        self.assertIn(repo_tmp.resolve(), repos)

        sid_deny = 'agy-tmp-redir-deny'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_deny, 'lastUserInput': 'T0',
                      'workspacePaths': [str(self.root)]})
        dec_deny = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_deny,
                                 'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd, 'Cwd': str(self.folder)}}})
        self.assertEqual(dec_deny.get('decision'), 'deny')

        sid_t2 = 'agy-tmp-redir-t2'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_t2, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        dec_ok = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid_t2,
                               'toolCall': {'name': 'run_command', 'args': {'CommandLine': cmd, 'Cwd': str(self.folder)}}})
        self.assertEqual(dec_ok.get('decision'), 'allow')
        self.assertEqual(next(iter(harness.read_session_state(sid_t2)['transient_call_repos'].values()))[0][3], [repo_tmp_key])

    def test_failed_file_tool_on_uncreated_plain_manifest_does_not_arm_or_clear_waiting(self):
        plain_p = self._make_extra_repo('plain_failed_file', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        plain_key = str(plain_p.resolve())
        approved_self = harness.sha(self.manifest.read_bytes())

        # Antigravity: failed edit_file / write_file on non-existent <plain_repo>/.quality-harness.json MUST NOT arm or clear waiting!
        sid = 'agy-failed-plain-manifest-file'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                      'workspacePaths': [str(self.root)]})
        rev_a = harness.arm(self.root, approved_self, sid, tier='t2')
        harness.update_binding(sid, waiting=True, expected=rev_a, reason='ждём владельца')
        for tool in ('edit_file', 'write_file'):
            dec = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                                'toolCall': {'name': tool, 'args': {'Path': str(plain_p / harness.MANIFEST)}}})
            self.assertEqual(dec.get('decision'), 'allow')
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': tool, 'args': {'Path': str(plain_p / harness.MANIFEST)}}})
            b = harness.read_binding(sid)
            self.assertNotIn(plain_key, b['repos'])
            self.assertTrue(b['waiting'])
            self.assertEqual(b['wait_reason'], 'ждём владельца')
            st = harness.read_session_state(sid)
            self.assertEqual(st['transient_call_repos'], {})
            self.assertFalse(st.get('needs_owner'))

        # Control: if MANIFEST existed at PreToolUse and vanished before PostToolUse, it MUST arm with manifest_error and clear waiting!
        repo_b = self._make_extra_repo('real_del_file_repo', with_manifest=True, extra_files=[('app.py', 'x = 1\n')])
        repo_b_key = str(repo_b.resolve())
        dec_b = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                              'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo_b / harness.MANIFEST)}}})
        self.assertEqual(dec_b.get('decision'), 'allow')
        (repo_b / harness.MANIFEST).unlink()
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo_b / harness.MANIFEST)}}})
        b2 = harness.read_binding(sid)
        self.assertIn(repo_b_key, b2['repos'])
        self.assertIn('удалён', b2['repos'][repo_b_key]['manifest_error'])
        self.assertFalse(b2['waiting'])

        # Codex: failed Edit / Write / Add File patch on plain repo MUST NOT arm, while Delete File / Move away MUST arm!
        cx = 'codex-failed-plain-manifest-file'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx, 'prompt': 'T2', 'cwd': str(self.folder)})
        for tname, tinput in [
            ('Edit', {'file_path': str(plain_p / harness.MANIFEST)}),
            ('Write', {'file_path': str(plain_p / harness.MANIFEST)}),
            ('apply_patch', f'*** Add File: {plain_p / harness.MANIFEST}\n+{{}}\n'),
        ]:
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
                          'tool_name': tname, 'tool_input': tinput})
            self.assertIsNone(harness.read_binding(cx), msg=tname)

        repo_mv = self.folder / 'codex_move_manifest_repo'
        repo_mv.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo_mv)], check=True)
        (repo_mv / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        (repo_mv / harness.MANIFEST).unlink()
        harness.hook({
            'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
            'tool_name': 'apply_patch',
            'tool_input': f'*** Update File: {repo_mv / harness.MANIFEST}\n*** Move to: {repo_mv / "moved.json"}\n',
        })
        b_cx = harness.read_binding(cx)
        self.assertIsNotNone(b_cx)
        self.assertIn(str(repo_mv.resolve()), b_cx['repos'])
        self.assertIn('удалён', b_cx['repos'][str(repo_mv.resolve())]['manifest_error'])

    def test_baseline_timeout_or_read_error_still_pins_or_requires_manifest_reapproval(self):
        from qh import constants as qh_c
        from qh import watch as qh_w

        # 1) Initial baseline fingerprint() timeout on a repo with existing gitignored MANIFEST MUST still pin approved_manifests!
        repo_t = self._make_extra_repo('timeout_ign_manifest', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        (repo_t / '.git' / 'info' / 'exclude').write_text(f'{harness.MANIFEST}\n', encoding='utf-8')
        orig_manifest = json.dumps({
            'task': 'full checks',
            'checks': [
                {'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']},
                {'id': 'c2', 'argv': ['/usr/bin/python3', '-c', 'pass']},
            ],
        }).encode('utf-8')
        (repo_t / harness.MANIFEST).write_bytes(orig_manifest)
        orig_sha = harness.sha(orig_manifest)
        repo_t_key = str(repo_t.resolve())

        # Case 1a: normal source edit after timeout MUST NOT trigger false manifest_needs_reapproval.
        sid_ok = 'cx-timeout-ok-edit'
        with patch.object(harness, 'fingerprint', side_effect=harness.NotVerified('timeout')):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_ok, 'prompt': 'T2', 'cwd': str(repo_t)})
        st_ok = harness.read_session_state(sid_ok)
        self.assertEqual(st_ok['watched_baselines'][repo_t_key]['wt'], qh_c.SNAPSHOT_FAILED_SENTINEL)
        self.assertEqual(st_ok['approved_manifests'].get(repo_t_key), orig_sha)
        (repo_t / 'app.py').write_text('x = 2\n', encoding='utf-8')
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_ok, 'cwd': str(repo_t),
                      'tool_name': 'Bash', 'tool_input': {'command': 'echo x > app.py'}})
        b_ok = harness.read_binding(sid_ok)
        self.assertIn(repo_t_key, b_ok['repos'])
        self.assertFalse(b_ok['repos'][repo_t_key]['manifest_needs_reapproval'])

        # Case 1b: weakening gitignored MANIFEST after timeout MUST force manifest_needs_reapproval=True!
        sid_bad = 'cx-timeout-weaken-manifest'
        with patch.object(harness, 'fingerprint', side_effect=harness.NotVerified('timeout')):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_bad, 'prompt': 'T2', 'cwd': str(repo_t)})
        weak = json.dumps({'task': 'weak', 'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}]})
        (repo_t / harness.MANIFEST).write_text(weak, encoding='utf-8')
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_bad, 'cwd': str(repo_t),
                      'tool_name': 'Bash', 'tool_input': {'command': f'echo x > {harness.MANIFEST}'}})
        b_bad = harness.read_binding(sid_bad)
        self.assertIn(repo_t_key, b_bad['repos'])
        self.assertTrue(b_bad['repos'][repo_t_key]['manifest_needs_reapproval'])

        # 2) deadline_deferred_roots MUST also pin/guard existing untracked MANIFEST!
        (repo_t / harness.MANIFEST).write_bytes(orig_manifest)
        sid_def = 'agy-deferred-weaken-manifest'
        with patch.object(harness, 'HOOK_BASELINE_BUDGET_SEC', 0.0):
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_def, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root), str(repo_t)]})
        self.assertEqual(harness.read_session_state(sid_def)['approved_manifests'].get(repo_t_key), orig_sha)
        (repo_t / harness.MANIFEST).write_text(weak, encoding='utf-8')
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_def,
                      'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'echo x', 'Cwd': str(repo_t)}}})
        self.assertTrue(harness.read_binding(sid_def)['repos'][repo_t_key]['manifest_needs_reapproval'])

        # 3) _manifest_head_info 'error' or read_control OSError MUST pin MANIFEST_UNVERIFIED_SENTINEL -> reapproval=True!
        (repo_t / harness.MANIFEST).write_bytes(orig_manifest)
        for tag, patch_ctx in [
            ('git-err', patch.object(qh_w, '_manifest_head_info', return_value=('error', None))),
            ('read-err', patch.object(qh_w, 'read_control', side_effect=OSError('EIO'))),
        ]:
            sid_e = f'cx-manifest-{tag}'
            with patch_ctx:
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_e, 'prompt': 'T2', 'cwd': str(repo_t)})
            st_e = harness.read_session_state(sid_e)
            self.assertEqual(st_e['approved_manifests'].get(repo_t_key), qh_c.MANIFEST_UNVERIFIED_SENTINEL, msg=tag)
            (repo_t / harness.MANIFEST).write_text(weak, encoding='utf-8')
            harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_e, 'cwd': str(repo_t),
                          'tool_name': 'Bash', 'tool_input': {'command': f'echo x > {harness.MANIFEST}'}})
            self.assertTrue(harness.read_binding(sid_e)['repos'][repo_t_key]['manifest_needs_reapproval'], msg=tag)
            (repo_t / harness.MANIFEST).write_bytes(orig_manifest)

    def test_pre_modified_tracked_manifest_committed_still_requires_reapproval(self):
        orig_manifest = json.dumps({
            'task': 'full',
            'checks': [
                {'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']},
                {'id': 'c2', 'argv': ['/usr/bin/python3', '-c', 'pass']},
            ],
        }).encode('utf-8')
        weak_manifest = json.dumps({
            'task': 'weak',
            'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        repo_m = self._make_extra_repo('pre_mod_manifest', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        (repo_m / harness.MANIFEST).write_bytes(orig_manifest)
        subprocess.run(['/usr/bin/git', '-C', str(repo_m), 'add', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_m), 'commit', '-q', '-m', 'add manifest'], check=True)
        head_sha = harness.sha(orig_manifest)
        repo_m_key = str(repo_m.resolve())

        # Locally modify tracked MANIFEST BEFORE turn start -> mismatch must still pin HEAD SHA!
        (repo_m / harness.MANIFEST).write_bytes(weak_manifest)
        sid = 'cx-pre-mod-commit'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(repo_m)})
        self.assertEqual(harness.read_session_state(sid)['approved_manifests'].get(repo_m_key), head_sha)
        subprocess.run(['/usr/bin/git', '-C', str(repo_m), 'add', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_m), 'commit', '-q', '-m', 'commit weak manifest'], check=True)
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid, 'cwd': str(repo_m),
                      'tool_name': 'Bash', 'tool_input': {'command': 'git commit -m weak'}})
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertTrue(b['repos'][repo_m_key]['manifest_needs_reapproval'])

        # Control: reverting a pre-modified manifest back to original HEAD SHA passes without false reapproval!
        subprocess.run(['/usr/bin/git', '-C', str(repo_m), 'reset', '--hard', '-q', 'HEAD~1'], check=True)
        (repo_m / harness.MANIFEST).write_bytes(weak_manifest)
        sid_rev = 'cx-pre-mod-revert'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_rev, 'prompt': 'T2', 'cwd': str(repo_m)})
        (repo_m / harness.MANIFEST).write_bytes(orig_manifest)
        (repo_m / 'app.py').write_text('x = 2\n', encoding='utf-8')
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': sid_rev, 'cwd': str(repo_m),
                      'tool_name': 'Bash', 'tool_input': {'command': 'echo x > app.py'}})
        self.assertFalse(harness.read_binding(sid_rev)['repos'][repo_m_key]['manifest_needs_reapproval'])

    def test_deleting_unpinned_manifest_then_writing_weak_manifest_still_requires_reapproval(self):
        weak_manifest = json.dumps({
            'task': 'weak',
            'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        weak_sha = harness.sha(weak_manifest)

        # Case 1: Codex apply_patch deletes unpinned manifest, then Write replaces it with weakened valid manifest.
        repo_u = self.folder / 'unpinned_del_rewrite'
        repo_u.mkdir()
        subprocess.run(['/usr/bin/git', 'init', '-q', str(repo_u)], check=True)
        (repo_u / harness.MANIFEST).write_bytes(self.manifest.read_bytes())
        repo_u_key = str(repo_u.resolve())
        cx = 'cx-unpinned-del-rewrite'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': cx, 'prompt': 'T2', 'cwd': str(self.folder)})
        (repo_u / harness.MANIFEST).unlink()
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
                      'tool_name': 'apply_patch', 'tool_input': f'*** Delete File: {repo_u / harness.MANIFEST}\n'})
        b1 = harness.read_binding(cx)
        self.assertTrue(b1['repos'][repo_u_key]['manifest_needs_reapproval'])
        (repo_u / harness.MANIFEST).write_bytes(weak_manifest)
        harness.hook({'hook_event_name': 'PostToolUse', 'session_id': cx, 'cwd': str(self.folder),
                      'tool_name': 'Write', 'tool_input': {'file_path': str(repo_u / harness.MANIFEST)}})
        b2 = harness.read_binding(cx)
        self.assertTrue(b2['repos'][repo_u_key]['manifest_needs_reapproval'])
        self.assertNotEqual(harness.read_session_state(cx)['approved_manifests'].get(repo_u_key), weak_sha)

        # Case 2: Pinned watched repo deleted then exact original bytes restored still clears manifest_error cleanly.
        repo_p = self._make_extra_repo('pinned_del_restore', with_manifest=True, extra_files=[('app.py', 'x = 1\n')])
        orig_bytes = (repo_p / harness.MANIFEST).read_bytes()
        repo_p_key = str(repo_p.resolve())
        sid_p = 'agy-pinned-del-restore'
        harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid_p, 'lastUserInput': 'T2',
                      'workspacePaths': [str(repo_p)]})
        (repo_p / harness.MANIFEST).unlink()
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_p,
                      'toolCall': {'name': 'edit_file', 'args': {'Path': str(repo_p / harness.MANIFEST)}}})
        self.assertIn('удалён', harness.read_binding(sid_p)['repos'][repo_p_key]['manifest_error'])
        (repo_p / harness.MANIFEST).write_bytes(orig_bytes)
        harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid_p,
                      'toolCall': {'name': 'write_file', 'args': {'Path': str(repo_p / harness.MANIFEST)}}})
        bp = harness.read_binding(sid_p)['repos'][repo_p_key]
        self.assertEqual(bp['manifest_error'], '')
        self.assertFalse(bp['manifest_needs_reapproval'])

    def test_mismatch_manifest_reads_pinned_head_oid_once(self):
        from qh import git_state as qh_gs
        from qh import watch as qh_w

        orig_manifest = json.dumps({
            'task': 'full',
            'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        weak_manifest = json.dumps({
            'task': 'weak',
            'checks': [{'id': 'c2', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        repo_s = self._make_extra_repo('single_show_mismatch', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        (repo_s / harness.MANIFEST).write_bytes(orig_manifest)
        subprocess.run(['/usr/bin/git', '-C', str(repo_s), 'add', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(repo_s), 'commit', '-q', '-m', 'orig'], check=True)
        head_oid = subprocess.check_output(['/usr/bin/git', '-C', str(repo_s), 'rev-parse', 'HEAD'], text=True).strip()
        (repo_s / harness.MANIFEST).write_bytes(weak_manifest)

        git_calls = []
        orig_git = qh_gs.git

        def spy_git(directory, *arguments, **kwargs):
            if arguments and arguments[0] in ('ls-tree', 'show'):
                git_calls.append(arguments)
            return orig_git(directory, *arguments, **kwargs)

        approved_map = {}
        with patch.object(qh_gs, 'git', side_effect=spy_git):
            ok = qh_w._record_approved_manifest(approved_map, repo_s, str(repo_s.resolve()))
        self.assertTrue(ok)
        self.assertEqual(approved_map[str(repo_s.resolve())], harness.sha(orig_manifest))
        self.assertEqual(
            git_calls,
            [('ls-tree', head_oid, '--', harness.MANIFEST), ('show', f'{head_oid}:{harness.MANIFEST}')],
        )

    def test_passive_agents_baseline_requires_reapproval_when_manifest_modified_and_committed(self):
        orig_manifest = json.dumps({
            'task': 'agents full',
            'checks': [
                {'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']},
                {'id': 'c2', 'argv': ['/usr/bin/python3', '-c', 'pass']},
            ],
        }).encode('utf-8')
        weak_manifest = json.dumps({
            'task': 'agents weak',
            'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        orig_sha = harness.sha(orig_manifest)

        fake_home = self.folder / 'fake_home_passive_manifest'
        agents_repo = fake_home / '.agents'
        agents_repo.mkdir(parents=True)
        subprocess.run(['/usr/bin/git', 'init', '-q', str(agents_repo)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'config', 'user.name', 'T'], check=True)
        (agents_repo / 'tool.py').write_text('x = 1\n', encoding='utf-8')
        (agents_repo / harness.MANIFEST).write_bytes(orig_manifest)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'add', 'tool.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'commit', '-q', '-m', 'init'], check=True)
        agents_key = str(agents_repo.resolve())
        fake_state = fake_home / '.local' / 'state'

        with patch.dict(os.environ, {'HOME': str(fake_home), 'XDG_STATE_HOME': str(fake_state)}):
            # Case 1: Clean ~/.agents at turn start -> single command modifies + commits MANIFEST from another cwd.
            sid = 'cx-passive-commit-weak'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})
            st = harness.read_session_state(sid)
            self.assertNotIn(agents_key, st['watched_baselines'])
            self.assertNotIn(agents_key, st['approved_manifests'])
            self.assertEqual(st['passive_baselines'][agents_key].get('manifest'), orig_sha)
            (agents_repo / harness.MANIFEST).write_bytes(weak_manifest)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'add', harness.MANIFEST], check=True)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'commit', '-q', '-m', 'weaken'], check=True)
            harness.hook({
                'hook_event_name': 'PostToolUse', 'session_id': sid, 'cwd': str(self.root),
                'tool_name': 'Bash', 'tool_input': {'command': f'git -C {agents_repo} commit -am weaken'},
            })
            b = harness.read_binding(sid)
            self.assertIsNotNone(b)
            self.assertIn(agents_key, b['repos'])
            self.assertTrue(b['repos'][agents_key]['manifest_needs_reapproval'])
            self.assertEqual(harness.read_session_state(sid)['approved_manifests'].get(agents_key), orig_sha)

            # Case 2: Pre-modified ~/.agents MANIFEST committed on first touch from another cwd -> reapproval=True.
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'reset', '--hard', '-q', 'HEAD~1'], check=True)
            (agents_repo / harness.MANIFEST).write_bytes(weak_manifest)
            sid2 = 'cx-passive-premod-commit'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid2, 'prompt': 'T2', 'cwd': str(self.root)})
            self.assertEqual(harness.read_session_state(sid2)['passive_baselines'][agents_key].get('manifest'), orig_sha)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'add', harness.MANIFEST], check=True)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'commit', '-q', '-m', 'commit premod'], check=True)
            harness.hook({
                'hook_event_name': 'PostToolUse', 'session_id': sid2, 'cwd': str(self.root),
                'tool_name': 'Bash', 'tool_input': {'command': f'git -C {agents_repo} commit -am premod'},
            })
            self.assertTrue(harness.read_binding(sid2)['repos'][agents_key]['manifest_needs_reapproval'])

            # Case 3 (Control): Normal code edit in ~/.agents (MANIFEST untouched) -> reapproval=False.
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'reset', '--hard', '-q', 'HEAD~1'], check=True)
            sid3 = 'cx-passive-normal-edit'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid3, 'prompt': 'T2', 'cwd': str(self.root)})
            (agents_repo / 'tool.py').write_text('x = 2\n', encoding='utf-8')
            harness.hook({
                'hook_event_name': 'PostToolUse', 'session_id': sid3, 'cwd': str(self.root),
                'tool_name': 'Bash', 'tool_input': {'command': f'echo x > {agents_repo / "tool.py"}'},
            })
            b3 = harness.read_binding(sid3)
            self.assertIn(agents_key, b3['repos'])
            self.assertFalse(b3['repos'][agents_key]['manifest_needs_reapproval'])

    def test_antigravity_pre_tool_use_inherits_passive_agents_manifest_and_unverified_sentinel(self):
        from qh import constants as qh_c
        from qh import watch as qh_w

        orig_manifest = json.dumps({
            'task': 'agents full',
            'checks': [
                {'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']},
                {'id': 'c2', 'argv': ['/usr/bin/python3', '-c', 'pass']},
            ],
        }).encode('utf-8')
        weak_manifest = json.dumps({
            'task': 'agents weak',
            'checks': [{'id': 'c1', 'argv': ['/usr/bin/python3', '-c', 'pass']}],
        }).encode('utf-8')
        orig_sha = harness.sha(orig_manifest)

        fake_home = self.folder / 'fake_home_agy_passive'
        agents_repo = fake_home / '.agents'
        agents_repo.mkdir(parents=True)
        subprocess.run(['/usr/bin/git', 'init', '-q', str(agents_repo)], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'config', 'user.email', 't@e.st'], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'config', 'user.name', 'T'], check=True)
        (agents_repo / 'tool.py').write_text('x = 1\n', encoding='utf-8')
        (agents_repo / harness.MANIFEST).write_bytes(orig_manifest)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'add', 'tool.py', harness.MANIFEST], check=True)
        subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'commit', '-q', '-m', 'init'], check=True)
        agents_key = str(agents_repo.resolve())
        fake_state = fake_home / '.local' / 'state'

        with patch.dict(os.environ, {'HOME': str(fake_home), 'XDG_STATE_HOME': str(fake_state)}):
            # Case 1: PreToolUse on ~/.agents AFTER weakened manifest was committed MUST inherit turn-start orig_sha!
            sid = 'agy-passive-inherit-sha'
            harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid, 'lastUserInput': 'T2',
                          'workspacePaths': [str(self.root)]})
            self.assertEqual(harness.read_session_state(sid)['passive_baselines'][agents_key]['manifest'], orig_sha)
            (agents_repo / harness.MANIFEST).write_bytes(weak_manifest)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'add', harness.MANIFEST], check=True)
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'commit', '-q', '-m', 'weaken'], check=True)
            dec = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid,
                                'toolCall': {'name': 'edit_file', 'args': {'Path': str(agents_repo / 'tool.py')}}})
            self.assertEqual(dec.get('decision'), 'allow')
            self.assertEqual(harness.read_session_state(sid)['approved_manifests'].get(agents_key), orig_sha)
            (agents_repo / 'tool.py').write_text('x = 2\n', encoding='utf-8')
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid,
                          'toolCall': {'name': 'edit_file', 'args': {'Path': str(agents_repo / 'tool.py')}}})
            self.assertTrue(harness.read_binding(sid)['repos'][agents_key]['manifest_needs_reapproval'])

            # Case 2: PreToolUse on ~/.agents MUST preserve <manifest-unverified> sentinel from passive_baselines!
            subprocess.run(['/usr/bin/git', '-C', str(agents_repo), 'reset', '--hard', '-q', 'HEAD~1'], check=True)
            sid2 = 'agy-passive-inherit-unverified'
            with patch.object(qh_w, '_manifest_head_info', return_value=('error', None)):
                harness.hook({'hookEventName': 'PreInvocation', 'conversationId': sid2, 'lastUserInput': 'T2',
                              'workspacePaths': [str(self.root)]})
            self.assertEqual(
                harness.read_session_state(sid2)['passive_baselines'][agents_key]['manifest'],
                qh_c.MANIFEST_UNVERIFIED_SENTINEL,
            )
            dec2 = harness.hook({'hookEventName': 'PreToolUse', 'conversationId': sid2,
                                 'toolCall': {'name': 'edit_file', 'args': {'Path': str(agents_repo / 'tool.py')}}})
            self.assertEqual(dec2.get('decision'), 'allow')
            self.assertEqual(
                harness.read_session_state(sid2)['approved_manifests'].get(agents_key),
                qh_c.MANIFEST_UNVERIFIED_SENTINEL,
            )
            (agents_repo / 'tool.py').write_text('x = 3\n', encoding='utf-8')
            harness.hook({'hookEventName': 'PostToolUse', 'conversationId': sid2,
                          'toolCall': {'name': 'edit_file', 'args': {'Path': str(agents_repo / 'tool.py')}}})
            self.assertTrue(harness.read_binding(sid2)['repos'][agents_key]['manifest_needs_reapproval'])

    def test_snapshot_manifest_head_info_shares_deadline_and_caps_hook_runtime(self):
        from qh import constants as qh_c
        from qh import git_state as qh_gs
        from qh import watch as qh_w

        # 1) _manifest_head_info shares ONE deadline across rev-parse/ls-tree/show and stops on expiry.
        clock = [100.0]
        seen_cmds = []

        def fake_mono():
            return clock[0]

        def slow_git(directory, *arguments, timeout=4, **kwargs):
            seen_cmds.append((arguments[0], round(timeout, 2)))
            clock[0] += 2.0
            if arguments[0] == 'rev-parse':
                return b'a' * 40 + b'\n'
            if arguments[0] == 'ls-tree':
                return b'100644 blob ' + b'b' * 40 + b'\t.quality-harness.json\n'
            return self.manifest.read_bytes()

        with patch.object(qh_gs.time, 'monotonic', side_effect=fake_mono), \
             patch.object(qh_gs, 'git', side_effect=slow_git):
            status, hsha = qh_gs._manifest_head_info(self.root, 'x' * 64, deadline=103.0)
        self.assertEqual((status, hsha), ('error', None))
        self.assertEqual([cmd for cmd, _ in seen_cmds], ['rev-parse', 'ls-tree'])
        self.assertLessEqual(seen_cmds[1][1], 1.01)

        # 2) UserPromptSubmit stays well below 10s when baseline exhausts 3s budget and Git calls take 2.5s each!
        vclock = [1000.0]

        def vmono():
            return vclock[0]

        def slow_make_baseline(root, *, budget_seconds=None, head_deadline=None):
            if budget_seconds is not None and budget_seconds > 0:
                vclock[0] += budget_seconds
            return {'wt': qh_c.SNAPSHOT_FAILED_SENTINEL, 'head': 'a' * 40}

        def slow_dirty_snap(root, *, deadline=None):
            if deadline is not None and vclock[0] >= deadline:
                raise harness.NotVerified('deadline')
            vclock[0] += 2.5
            return {}

        def slow_manifest_git(directory, *arguments, timeout=4, **kwargs):
            if '--show-toplevel' in arguments:
                return os.fsencode(self.root.resolve()) + b'\n'
            if timeout < 2.5:
                vclock[0] += timeout
                raise harness.NotVerified('git timeout')
            vclock[0] += 2.5
            if arguments and arguments[0] == 'ls-tree':
                return b'100644 blob ' + b'b' * 40 + b'\t.quality-harness.json\n'
            if arguments and arguments[0] == 'show':
                return self.manifest.read_bytes()
            return b'a' * 40 + b'\n'

        sid = 'cx-slow-git-capped-prompt'
        start_t = vclock[0]
        with patch.object(qh_w.time, 'monotonic', side_effect=vmono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=vmono), \
             patch.object(qh_w, '_make_baseline', side_effect=slow_make_baseline), \
             patch.object(qh_w, '_dirty_file_snapshot', side_effect=slow_dirty_snap), \
             patch.object(qh_gs, 'git', side_effect=slow_manifest_git):
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})
        elapsed = vclock[0] - start_t
        self.assertLess(elapsed, 8.0)
        st = harness.read_session_state(sid)
        self.assertEqual(st['owner_tier'], 't2')
        self.assertEqual(st['approved_manifests'].get(str(self.root.resolve())), qh_c.MANIFEST_UNVERIFIED_SENTINEL)

    def test_make_baseline_and_multi_bound_prompt_respect_single_budget_below_hook_timeout(self):
        from qh import constants as qh_c
        from qh import git_state as qh_gs
        from qh import watch as qh_w

        # 1) _make_baseline MUST NOT spend 2 * budget_seconds when _current_head uses most of budget_seconds or fails.
        bclock = [500.0]
        fp_calls = []

        def bmono():
            return bclock[0]

        def slow_head(root, *, timeout=4):
            bclock[0] += min(timeout, 2.85)
            return 'a' * 40

        with patch.object(qh_gs.time, 'monotonic', side_effect=bmono), \
             patch.object(qh_gs, '_current_head', side_effect=slow_head), \
             patch.object(harness, 'fingerprint', side_effect=lambda *a, **kw: fp_calls.append(kw) or 'x' * 64):
            res_low = harness._make_baseline(self.root, budget_seconds=3.0)
        self.assertEqual(res_low, {'wt': qh_c.SNAPSHOT_FAILED_SENTINEL, 'head': 'a' * 40})
        self.assertEqual(fp_calls, [])
        self.assertLessEqual(bclock[0] - 500.0, 3.0)

        with patch.object(qh_gs, '_current_head', return_value=qh_c.HEAD_ERROR), \
             patch.object(harness, 'fingerprint', side_effect=lambda *a, **kw: fp_calls.append(kw) or 'x' * 64):
            res_err = harness._make_baseline(self.root, budget_seconds=3.0)
        self.assertEqual(res_err, {'wt': qh_c.SNAPSHOT_FAILED_SENTINEL, 'head': qh_c.HEAD_ERROR})
        self.assertEqual(fp_calls, [])

        # 2) UserPromptSubmit with 3 already-bound external repos + slow --show-toplevel (4s) stays well under 10s!
        ext_repos = [
            self._make_extra_repo(f'bound_slow_{i}', with_manifest=True, extra_files=[('app.py', 'x = 1\n')])
            for i in range(3)
        ]
        sid = 'cx-multi-bound-slow-toplevel'
        approved_self = harness.sha(self.manifest.read_bytes())
        for er in ext_repos:
            harness.arm(er, approved_self, sid, tier='t2')

        mclock = [2000.0]

        def mmono():
            return mclock[0]

        def slow_git(directory, *arguments, timeout=4, **kwargs):
            # Every Git call takes 3.2s; respects passed timeout!
            if timeout < 3.2:
                mclock[0] += max(0.0, timeout)
                raise harness.NotVerified('git timeout')
            mclock[0] += 3.2
            if '--show-toplevel' in arguments:
                return os.fsencode(Path(directory).resolve()) + b'\n'
            return b'a' * 40 + b'\n'

        start_t = mclock[0]
        with patch.object(qh_w.time, 'monotonic', side_effect=mmono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mmono), \
             patch.object(qh_gs, 'git', side_effect=slow_git):
            harness.hook({
                'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.folder),
            })
        elapsed = mclock[0] - start_t
        self.assertLess(elapsed, 8.0)
        st = harness.read_session_state(sid)
        self.assertEqual(st['owner_tier'], 't2')
        for er in ext_repos:
            self.assertIn(str(er.resolve()), st['watched_baselines'])

    def test_post_tool_use_caps_total_runtime_and_arms_all_external_repos_before_hook_timeout(self):
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        # Case 1: Codex apply_patch touching 2 newly discovered external repos under 1.5s/git-call MUST finish < 9.0s & arm BOTH!
        ext1 = self._make_extra_repo('ptu_slow_ext1', with_manifest=True, extra_files=[('a.py', 'x = 1\n')])
        ext2 = self._make_extra_repo('ptu_slow_ext2', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        (ext1 / 'a.py').write_text('x = 2\n', encoding='utf-8')
        (ext2 / 'b.py').write_text('y = 2\n', encoding='utf-8')
        sid1 = 'cx-ptu-apply-patch-budget'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid1, 'prompt': 'T2', 'cwd': str(self.folder)})

        pclock = [3000.0]

        def pmono():
            return pclock[0]

        orig_git = qh_gs.git

        def slow_real_git(directory, *arguments, timeout=4, **kwargs):
            if timeout < 1.5:
                pclock[0] += max(0.0, timeout)
                raise harness.NotVerified('git timeout')
            pclock[0] += 1.5
            return orig_git(directory, *arguments, timeout=timeout, **kwargs)

        patch_text = f'*** Update File: {ext1 / "a.py"}\n*** Update File: {ext2 / "b.py"}\n'
        start_1 = pclock[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=pmono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=pmono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=pmono), \
             patch.object(qh_w.time, 'monotonic', side_effect=pmono), \
             patch.object(qh_gs, 'git', side_effect=slow_real_git):
            harness.hook({
                'hook_event_name': 'PostToolUse', 'session_id': sid1, 'cwd': str(self.folder),
                'tool_name': 'apply_patch', 'tool_input': patch_text,
            })
        elapsed_1 = pclock[0] - start_1
        self.assertLess(elapsed_1, 9.5)
        b1 = harness.read_binding(sid1)
        self.assertIsNotNone(b1)
        self.assertIn(str(ext1.resolve()), b1['repos'])
        self.assertIn(str(ext2.resolve()), b1['repos'])

        # Case 2: Codex Bash touching workspace + 1 new external repo under 1.4s/git-call (both discovered within 3s probe)
        # MUST finish < 9.5s & arm BOTH, and under 2.4s/git-call (probe timeout) MUST stay < 9.5s & fail-closed needs_owner=True!
        ext3 = self._make_extra_repo('ptu_slow_bash_ext', with_manifest=True, extra_files=[('c.py', 'z = 1\n')])
        sid2 = 'cx-ptu-bash-budget'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid2, 'prompt': 'T2', 'cwd': str(self.root)})
        self.source.write_text('value = 99\n', encoding='utf-8')
        (ext3 / 'c.py').write_text('z = 2\n', encoding='utf-8')

        for delay, expect_ext3, tag in [(1.4, True, 'both-discovered'), (2.4, False, 'probe-overflow')]:
            sid_b = f'{sid2}-{tag}'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_b, 'prompt': 'T2', 'cwd': str(self.root)})
            self.source.write_text(f'value = {delay}\n', encoding='utf-8')
            (ext3 / 'c.py').write_text(f'z = {delay}\n', encoding='utf-8')
            b2clock = [4000.0]

            def b2mono(clk=b2clock):
                return clk[0]

            def slower_real_git(directory, *arguments, timeout=4, _d=delay, _clk=b2clock, **kwargs):
                if timeout < _d:
                    _clk[0] += max(0.0, timeout)
                    raise harness.NotVerified('git timeout')
                _clk[0] += _d
                return orig_git(directory, *arguments, timeout=timeout, **kwargs)

            start_2 = b2clock[0]
            with patch.object(qh_h.time, 'monotonic', side_effect=b2mono), \
                 patch.object(qh_gs.time, 'monotonic', side_effect=b2mono), \
                 patch.object(qh_ss.time, 'monotonic', side_effect=b2mono), \
                 patch.object(qh_w.time, 'monotonic', side_effect=b2mono), \
                 patch.object(qh_gs, 'git', side_effect=slower_real_git):
                harness.hook({
                    'hook_event_name': 'PostToolUse', 'session_id': sid_b, 'cwd': str(self.root),
                    'tool_name': 'Bash', 'tool_input': {'command': f'echo x > {self.source} && echo y > {ext3 / "c.py"}'},
                })
            elapsed_2 = b2clock[0] - start_2
            self.assertLess(elapsed_2, 9.5, msg=tag)
            b2 = harness.read_binding(sid_b)
            self.assertIsNotNone(b2, msg=tag)
            self.assertIn(str(self.root.resolve()), b2['repos'], msg=tag)
            if expect_ext3:
                self.assertIn(str(ext3.resolve()), b2['repos'], msg=tag)
            else:
                self.assertTrue(harness.read_session_state(sid_b).get('needs_owner'), msg=tag)

    def test_make_baseline_preserves_head_under_fallback_and_avoids_false_arm_on_second_repo(self):
        from qh import constants as qh_c
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        repo2 = self._make_extra_repo('ws_repo2_r27', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        sid = 'ag-r27-head-fallback'
        clk = [5000.0]

        def mono():
            return clk[0]

        orig_fp = qh_gs.fingerprint
        orig_git = qh_gs.git

        def slow_repo1_fp(root, *, budget_seconds=8.0):
            if Path(root).resolve() == self.root.resolve():
                clk[0] += max(0.0, budget_seconds) + 0.05
                raise harness.NotVerified('slow repo1 fp')
            return orig_fp(root, budget_seconds=budget_seconds)

        def fast_git(directory, *arguments, timeout=4, **kwargs):
            clk[0] += 0.01
            return orig_git(directory, *arguments, timeout=timeout, **kwargs)

        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(harness, 'fingerprint', side_effect=slow_repo1_fp), \
             patch.object(qh_gs, 'git', side_effect=fast_git):
            harness.hook({
                'hookEventName': 'PreInvocation',
                'conversationId': sid,
                'lastUserInput': 'read only question',
                'cwd': str(self.root),
                'workspacePaths': [str(self.root), str(repo2)],
            })
            st = harness.read_session_state(sid)
            r2_key = str(repo2.resolve())
            self.assertIn(r2_key, st['watched_baselines'])
            self.assertEqual(st['watched_baselines'][r2_key]['wt'], qh_c.SNAPSHOT_FAILED_SENTINEL)
            self.assertNotEqual(st['watched_baselines'][r2_key]['head'], qh_c.HEAD_ERROR)
            self.assertTrue(qh_ss.watch_dirty_snapshot_path(sid, repo2).exists())

            # Direct _make_baseline check with expired fingerprint budget but active head_deadline.
            direct = qh_gs._make_baseline(repo2, budget_seconds=-0.5, head_deadline=clk[0] + 1.5)
            self.assertEqual(direct['wt'], qh_c.SNAPSHOT_FAILED_SENTINEL)
            self.assertNotEqual(direct['head'], qh_c.HEAD_ERROR)

            # Read-only turn Stop must NOT falsely arm untouched repo2 or repo1.
            harness.stop({
                'hookEventName': 'Stop',
                'conversationId': sid,
                'lastUserInput': 'read only question',
                'cwd': str(self.root),
            })
        self.assertIsNone(harness.read_binding(sid))

    def test_refresh_watched_baseline_preserves_watch_dirty_after_slow_fingerprint_on_finish_and_wait(self):
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        root_key = str(self.root.resolve())
        orig_fp = qh_gs.fingerprint
        orig_git = qh_gs.git

        for mode in ('finish', 'wait'):
            sid = f'cx-r27-refresh-{mode}'
            harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})
            rev = harness.arm(self.root, approved, sid)
            if mode == 'finish':
                harness.verify(self.root, approved, sid)
                self.seed_full_t2_reviews(self.root, session=sid)

            clk = [6000.0]

            def mono(c=clk):
                return c[0]

            def slow_hook_fp(root, *, budget_seconds=8.0, c=clk):
                if budget_seconds <= 3.5:
                    c[0] += max(0.0, budget_seconds) + 0.05
                    raise harness.NotVerified('slow hook fp')
                return orig_fp(root, budget_seconds=budget_seconds)

            def fast_git(directory, *arguments, timeout=4, c=clk, **kwargs):
                c[0] += 0.01
                return orig_git(directory, *arguments, timeout=timeout, **kwargs)

            with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
                 patch.object(qh_w.time, 'monotonic', side_effect=mono), \
                 patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
                 patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
                 patch.object(harness, 'fingerprint', side_effect=slow_hook_fp), \
                 patch.object(qh_gs, 'git', side_effect=fast_git):
                if mode == 'finish':
                    harness.finish(sid, rev)
                else:
                    harness.update_binding(sid, waiting=True, expected=rev, reason='paused')

                self.assertTrue(qh_ss.watch_dirty_snapshot_path(sid, self.root).exists(), msg=mode)
                harness.hook({
                    'hook_event_name': 'PostToolUse',
                    'session_id': sid,
                    'cwd': str(self.root),
                    'tool_name': 'Bash',
                    'tool_input': {'command': 'git status'},
                })
                binding = harness.read_binding(sid)
                self.assertIsNotNone(binding, msg=mode)
                if mode == 'finish':
                    self.assertIsNotNone(binding['repos'][root_key].get('finish'))
                else:
                    self.assertTrue(binding.get('waiting'))

                # Tight deadline PostToolUse refresh must also reserve time for watch-dirty instead of unlinking it.
                with qh_ss.exclusive(qh_ss.binding_path(sid), blocking=True):
                    qh_ss._refresh_watched_baseline_locked(sid, self.root, deadline=clk[0] + 1.5)
                self.assertTrue(qh_ss.watch_dirty_snapshot_path(sid, self.root).exists(), msg=f'{mode}-deadline')

    def test_post_tool_use_counts_initial_lock_wait_against_hook_deadline(self):
        from contextlib import contextmanager
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import tier_parser as qh_tp
        from qh import watch as qh_w

        ext1 = self._make_extra_repo('r27_lock_ext1', with_manifest=True, extra_files=[('a.py', 'x = 1\n')])
        ext2 = self._make_extra_repo('r27_lock_ext2', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        sid = 'cx-r27-lock-wait-budget'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.folder)})
        (ext1 / 'a.py').write_text('x = 2\n', encoding='utf-8')
        (ext2 / 'b.py').write_text('y = 2\n', encoding='utf-8')

        clk = [7000.0]
        lock_calls = [0]

        def mono():
            return clk[0]

        orig_excl = qh_ss.exclusive
        orig_git = qh_gs.git

        @contextmanager
        def delayed_first_lock(path, **kwargs):
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clk[0] += 4.5
            with orig_excl(path, **kwargs) as fd:
                yield fd

        def slow_git(directory, *arguments, timeout=4, **kwargs):
            if timeout < 1.4:
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('git timeout')
            clk[0] += 1.4
            return orig_git(directory, *arguments, timeout=timeout, **kwargs)

        start_t = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_tp.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=delayed_first_lock), \
             patch.object(qh_gs, 'git', side_effect=slow_git):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid,
                'cwd': str(self.folder),
                'tool_name': 'Bash',
                'tool_input': {'command': f'echo x > {ext1 / "a.py"} && echo y > {ext2 / "b.py"}'},
            })
        elapsed = clk[0] - start_t
        self.assertLess(elapsed, 9.5)
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertIn(str(ext1.resolve()), b['repos'])
        self.assertIn(str(ext2.resolve()), b['repos'])

    def test_user_prompt_submit_t2_to_t0_bounds_multi_repo_verification_within_hook_timeout(self):
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import tier_parser as qh_tp
        from qh import watch as qh_w

        r2 = self._make_extra_repo('r27_t0_r2', with_manifest=True, extra_files=[('b.py', 'b = 1\n')])
        r3 = self._make_extra_repo('r27_t0_r3', with_manifest=True, extra_files=[('c.py', 'c = 1\n')])
        r4 = self._make_extra_repo('r27_t0_r4', with_manifest=True, extra_files=[('d.py', 'd = 1\n')])
        sid = 'cx-r27-t2-to-t0-budget'
        ws_paths = [str(self.root), str(r2), str(r3), str(r4)]
        harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2',
            'cwd': str(self.root), 'workspacePaths': ws_paths,
        })
        for repo in (self.root, r2, r3, r4):
            msha = hashlib.sha256((repo / harness.MANIFEST).read_bytes()).hexdigest()
            harness.arm(repo, msha, sid)
        pre_b = harness.read_binding(sid)
        self.assertTrue(pre_b['explicit_arm'])
        rev = pre_b['revision']
        harness.update_binding(sid, waiting=True, expected=rev, reason='plan')

        clk = [8000.0]

        def mono():
            return clk[0]

        orig_fp = qh_gs.fingerprint

        def slow_fp_27(root, *, budget_seconds=8.0):
            if budget_seconds < 2.7:
                clk[0] += max(0.0, budget_seconds)
                raise harness.NotVerified('fp budget exceeded')
            clk[0] += 2.7
            return orig_fp(root, budget_seconds=8.0)

        new_prompt = 'T0, только опечатка в README.md'
        start_t = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_tp.time, 'monotonic', side_effect=mono), \
             patch.object(harness, 'fingerprint', side_effect=slow_fp_27):
            res = harness.hook({
                'hook_event_name': 'UserPromptSubmit',
                'session_id': sid,
                'prompt': new_prompt,
                'cwd': str(self.root),
            })
        elapsed = clk[0] - start_t
        self.assertLess(elapsed, 9.0)
        st = harness.read_session_state(sid)
        self.assertEqual(st['owner_tier'], 't2')
        self.assertEqual(st['prompt_hash'], harness.sha(new_prompt.encode('utf-8')))
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertEqual(b['tier'], 't2')
        ctx = res.get('hookSpecificOutput', {}).get('additionalContext', '')
        self.assertIn('Не удалось подтвердить переход на T0', ctx)

    def test_walk_repo_digest_bounds_submodule_repository_probe_by_deadline(self):
        from qh import git_state as qh_gs

        sub_src = self._make_extra_repo('r27_sub_src', with_manifest=False, extra_files=[('s.py', 's = 1\n')])
        parent = self._make_extra_repo('r27_sub_parent', with_manifest=True, extra_files=[('p.py', 'p = 1\n')])
        subprocess.run(
            ['git', '-C', str(parent), '-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub_src), 'sub'],
            check=True, capture_output=True,
        )
        subprocess.run(['git', '-C', str(parent), 'commit', '-m', 'add sub'], check=True, capture_output=True)

        orig_repo = qh_gs.repository
        seen_calls = []

        def spy_repository(cwd, *, timeout=4):
            seen_calls.append((Path(cwd).resolve(), timeout))
            return orig_repo(cwd, timeout=timeout)

        with patch.object(qh_gs, 'repository', side_effect=spy_repository):
            qh_gs._walk_repo_digest(parent.resolve(), time.monotonic() + 0.4, 0, budget=None)

        sub_path = (parent / 'sub').resolve()
        sub_timeouts = [to for cwd, to in seen_calls if cwd == sub_path]
        self.assertEqual(len(sub_timeouts), 1)
        self.assertLessEqual(sub_timeouts[0], 0.45)

    def test_snapshot_watched_roots_preserves_init_root_approved_manifest_under_tight_deadline(self):
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        ext_init = self._make_extra_repo('r27_init_approved', with_manifest=False, extra_files=[('app.py', 'x = 1\n')])
        sid = 'ag-r27-init-approved'
        harness.hook({
            'hookEventName': 'PreInvocation',
            'conversationId': sid,
            'lastUserInput': 'T2: init ext',
            'cwd': str(self.root),
            'workspacePaths': [str(self.root)],
        })
        pre_res = harness.hook({
            'hookEventName': 'PreToolUse',
            'conversationId': sid,
            'toolCall': {'name': 'write_file', 'args': {'Path': str(ext_init / harness.MANIFEST)}},
        })
        self.assertEqual(pre_res.get('decision'), 'allow')

        raw_manifest = self.manifest.read_bytes()
        (ext_init / harness.MANIFEST).write_bytes(raw_manifest)
        expected_sha = harness.sha(raw_manifest)
        ekey = str(ext_init.resolve())

        clk = [9000.0]

        def mono():
            return clk[0]

        orig_arm_dirty = qh_w._arm_dirty_repo

        def arm_then_expire(*args, **kwargs):
            res = orig_arm_dirty(*args, **kwargs)
            clk[0] += 6.0
            return res

        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w, '_arm_dirty_repo', side_effect=arm_then_expire):
            harness.hook({
                'hookEventName': 'PreInvocation',
                'conversationId': sid,
                'lastUserInput': 'T2: next turn',
                'cwd': str(self.root),
                'workspacePaths': [str(self.root)],
            })

        st = harness.read_session_state(sid)
        self.assertEqual(st['approved_manifests'].get(ekey), expected_sha)

        (ext_init / 'app.py').write_text('x = 2\n', encoding='utf-8')
        harness.hook({
            'hookEventName': 'PostToolUse',
            'conversationId': sid,
            'toolCall': {'name': 'edit_file', 'args': {'Path': str(ext_init / 'app.py')}},
        })
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertFalse(b['repos'][ekey]['manifest_needs_reapproval'])

    def test_post_tool_use_monotonic_stage_deadlines_avoid_false_arm_after_lock_wait_and_probe(self):
        from contextlib import contextmanager
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        plain_ext = self._make_extra_repo('r28_plain_ext', with_manifest=False, extra_files=[('a.py', 'x = 1\n')])
        plain_sub = plain_ext / 'sub'
        plain_sub.mkdir()
        (plain_sub / 'b.py').write_text('y = 1\n', encoding='utf-8')
        sid = 'cx-r28-monotonic-bash'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})

        clk = [10000.0]
        lock_calls = [0]
        orig_excl = qh_ss.exclusive
        orig_git = qh_gs.git

        def mono():
            return clk[0]

        @contextmanager
        def delayed_first_lock(path, **kwargs):
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clk[0] += 4.5
            with orig_excl(path, **kwargs) as fd:
                yield fd

        def slow_probe_fast_check_git(directory, *arguments, timeout=4, **kwargs):
            delay = 1.1 if '--show-toplevel' in arguments else 0.01
            if timeout < delay:
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('git timeout')
            clk[0] += delay
            return orig_git(directory, *arguments, timeout=timeout, **kwargs)

        start_t = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=delayed_first_lock), \
             patch.object(qh_gs, 'git', side_effect=slow_probe_fast_check_git):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid,
                'cwd': str(self.root),
                'tool_name': 'Bash',
                'tool_input': {'command': f'echo x > {plain_ext / "a.py"} && echo y > {plain_sub / "b.py"}'},
            })
        self.assertLess(clk[0] - start_t, 9.5)
        self.assertIsNone(harness.read_binding(sid))

        # File-tool branch: del_deadline must remain active after lock wait + probe (t = +5.6s > old +5.5s).
        sid_f = 'cx-r28-monotonic-file'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_f, 'prompt': 'T2', 'cwd': str(self.root)})
        clk[0] = 11000.0
        lock_calls[0] = 0
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=delayed_first_lock), \
             patch.object(qh_gs, 'git', side_effect=slow_probe_fast_check_git):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid_f,
                'cwd': str(self.root),
                'tool_name': 'Write',
                'tool_input': {'file_path': str(plain_ext / harness.MANIFEST)},
            })
        self.assertIsNone(harness.read_binding(sid_f))

    def test_snapshot_watched_roots_uses_fallback_deadline_for_deferred_workspace_roots_and_prior_tier(self):
        from contextlib import contextmanager
        from qh import constants as qh_c
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        repo2 = self._make_extra_repo('r28_deferred_r2', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        r2_key = str(repo2.resolve())
        orig_try_repo = qh_w.try_repository
        orig_excl = qh_ss.exclusive

        # Case A: Repo 1 probe exhausts 3s fp_deadline; Repo 2 deferred must still capture HEAD + watch-dirty in fallback.
        sid_ro = 'ag-r28-deferred-ro'
        clk = [12000.0]

        def mono():
            return clk[0]

        def slow_first_try_repo(raw_path, **kwargs):
            if Path(raw_path).resolve() == self.root.resolve() and clk[0] < 12003.0:
                clk[0] += 3.05
                return self.root.resolve()
            clk[0] += 0.01
            return orig_try_repo(raw_path, **kwargs)

        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w, 'try_repository', side_effect=slow_first_try_repo):
            harness.hook({
                'hookEventName': 'PreInvocation',
                'conversationId': sid_ro,
                'lastUserInput': 'read only query',
                'cwd': str(self.root),
                'workspacePaths': [str(self.root), str(repo2)],
            })
            st_ro = harness.read_session_state(sid_ro)
            self.assertIn(r2_key, st_ro['watched_baselines'])
            self.assertNotEqual(st_ro['watched_baselines'][r2_key]['head'], qh_c.HEAD_ERROR)
            self.assertTrue(qh_ss.watch_dirty_snapshot_path(sid_ro, repo2).exists())
            harness.stop({
                'hookEventName': 'Stop',
                'conversationId': sid_ro,
                'lastUserInput': 'read only query',
                'cwd': str(self.root),
            })
        self.assertIsNone(harness.read_binding(sid_ro))

        # Case B: Previously watched repo edited during T0 turn must NOT skip prior_changed under prev_owner_tier!
        sid_t0 = 'ag-r28-deferred-t0'
        harness.hook({
            'hookEventName': 'PreInvocation',
            'conversationId': sid_t0,
            'lastUserInput': 'T0: only readme',
            'cwd': str(self.root),
            'workspacePaths': [str(self.root), str(repo2)],
        })
        (repo2 / 'b.py').write_text('y = 2\n', encoding='utf-8')
        clk[0] = 12000.0
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w, 'try_repository', side_effect=slow_first_try_repo):
            harness.hook({
                'hookEventName': 'PreInvocation',
                'conversationId': sid_t0,
                'lastUserInput': 'продолжай проверку',
                'cwd': str(self.root),
                'workspacePaths': [str(self.root), str(repo2)],
            })
        b_t0 = harness.read_binding(sid_t0)
        self.assertIsNotNone(b_t0)
        self.assertIn(r2_key, b_t0['repos'])
        self.assertTrue(bool(b_t0['repos'][r2_key].get('tier_violation')))

        # Case C: Non-T0 prompt after 4.5s lock wait gets event_deadline (7.5s, 3.0s left) instead of rigid 5.0s cap!
        sid_lock = 'cx-r28-pre-lock-non-t0'
        clk[0] = 13000.0
        lock_calls = [0]
        orig_fp = qh_gs.fingerprint

        @contextmanager
        def delayed_pre_lock(path, **kwargs):
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clk[0] += 4.5
            with orig_excl(path, **kwargs) as fd:
                yield fd

        def fp_08(root, *, budget_seconds=8.0):
            if budget_seconds < 0.8:
                clk[0] += max(0.0, budget_seconds)
                raise harness.NotVerified('fp timeout')
            clk[0] += 0.8
            return orig_fp(root, budget_seconds=8.0)

        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=delayed_pre_lock), \
             patch.object(harness, 'fingerprint', side_effect=fp_08):
            harness.hook({
                'hook_event_name': 'UserPromptSubmit',
                'session_id': sid_lock,
                'prompt': 'T2: normal prompt',
                'cwd': str(self.root),
            })
        st_lock = harness.read_session_state(sid_lock)
        self.assertNotEqual(st_lock['watched_baselines'][str(self.root.resolve())]['wt'], qh_c.SNAPSHOT_FAILED_SENTINEL)

    def test_post_tool_use_arms_discovered_repo_and_marks_needs_owner_on_first_lock_within_timeout(self):
        from contextlib import contextmanager
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        ext1 = self._make_extra_repo('r28_lock_arm_ext1', with_manifest=True, extra_files=[('a.py', 'x = 1\n')])
        ext2 = self._make_extra_repo('r28_lock_arm_ext2', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        (ext1 / 'a.py').write_text('x = 2\n', encoding='utf-8')
        sid = 'cx-r28-arm-and-needs-owner'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.folder)})

        clk = [14000.0]
        lock_calls = [0]
        orig_excl = qh_ss.exclusive
        orig_find = qh_h.find_manifest_root

        def mono():
            return clk[0]

        def find_fail_second(target):
            if str(ext2.resolve()) in str(Path(target).resolve()):
                clk[0] += 1.0
                raise harness.NotVerified('probe error on target 2')
            return orig_find(target)

        # Case 1: Lock contended until t = +6.25s; first acquired lock MUST save BOTH ext1 and needs_owner=True < 9.5s!
        @contextmanager
        def contended_until_625(path, *, blocking=False, timeout=5.0):
            lock_calls[0] += 1
            if lock_calls[0] >= 2 and clk[0] < 14006.25:
                wait_need = 14006.25 - clk[0]
                if timeout < wait_need:
                    clk[0] += max(0.0, timeout)
                    raise harness.NotVerified('lock timeout')
                clk[0] = 14006.25
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        patch_text = f'*** Update File: {ext1 / "a.py"}\n*** Update File: {ext2 / "b.py"}\n'
        start_t = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'find_manifest_root', side_effect=find_fail_second), \
             patch.object(qh_h, 'exclusive', side_effect=contended_until_625), \
             patch.object(qh_ss, 'exclusive', side_effect=contended_until_625):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid,
                'cwd': str(self.folder),
                'tool_name': 'apply_patch',
                'tool_input': patch_text,
            })
        self.assertLess(clk[0] - start_t, 9.5)
        b = harness.read_binding(sid)
        self.assertIsNotNone(b)
        self.assertIn(str(ext1.resolve()), b['repos'])
        self.assertTrue(harness.read_session_state(sid).get('needs_owner'))

        # Case 2: Lock stays permanently contended after initial read; PostToolUse MUST finish < 9.8s (not 11s+!).
        sid2 = 'cx-r28-perm-contended'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid2, 'prompt': 'T2', 'cwd': str(self.folder)})
        clk[0] = 15000.0
        lock_calls[0] = 0

        @contextmanager
        def perm_contended(path, *, blocking=False, timeout=5.0):
            lock_calls[0] += 1
            if lock_calls[0] >= 2:
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('lock timeout')
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        start_2 = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'find_manifest_root', side_effect=find_fail_second), \
             patch.object(qh_h, 'exclusive', side_effect=perm_contended), \
             patch.object(qh_ss, 'exclusive', side_effect=perm_contended):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid2,
                'cwd': str(self.folder),
                'tool_name': 'apply_patch',
                'tool_input': patch_text,
            })
        self.assertLess(clk[0] - start_2, 9.8)

    def test_post_tool_use_retries_needs_owner_when_auto_arm_session_state_write_fails(self):
        from qh import hooks as qh_h
        from qh import session_store as qh_ss

        ext1 = self._make_extra_repo('r29_eio_ext1', with_manifest=True, extra_files=[('a.py', 'x = 1\n')])
        ext2 = self._make_extra_repo('r29_eio_ext2', with_manifest=True, extra_files=[('b.py', 'y = 1\n')])
        (ext1 / 'a.py').write_text('x = 2\n', encoding='utf-8')

        # Case 1 (is_file_tool): single write_session_state EIO inside _auto_arm_repo_locked MUST retry via _safe_mark_needs_owner!
        sid1 = 'cx-r29-file-eio-retry'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid1, 'prompt': 'T2', 'cwd': str(self.folder)})
        orig_find = qh_h.find_manifest_root
        orig_write = qh_ss.write_session_state
        fail_once = [True]

        def find_fail_second(target):
            if str(ext2.resolve()) in str(Path(target).resolve()):
                raise harness.NotVerified('probe fail on ext2')
            return orig_find(target)

        def write_fail_on_piggyback(session, st):
            if fail_once[0] and st.get('needs_owner'):
                fail_once[0] = False
                raise OSError('transient EIO on piggyback write_session_state')
            return orig_write(session, st)

        patch_text = f'*** Update File: {ext1 / "a.py"}\n*** Update File: {ext2 / "b.py"}\n'
        with patch.object(qh_h, 'find_manifest_root', side_effect=find_fail_second), \
             patch.object(qh_ss, 'write_session_state', side_effect=write_fail_on_piggyback):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid1,
                'cwd': str(self.folder),
                'tool_name': 'apply_patch',
                'tool_input': patch_text,
            })
        b1 = harness.read_binding(sid1)
        self.assertIsNotNone(b1)
        self.assertIn(str(ext1.resolve()), b1['repos'])
        self.assertTrue(harness.read_session_state(sid1).get('needs_owner'))

        # Case 2 (is_cmd_tool): single write_session_state EIO inside _auto_arm_repo_locked MUST also retry needs_owner!
        sid2 = 'cx-r29-cmd-eio-retry'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid2, 'prompt': 'T2', 'cwd': str(self.root)})
        self.source.write_text('answer = 999\n', encoding='utf-8')
        fail_once[0] = True
        with patch.object(qh_ss, 'write_session_state', side_effect=write_fail_on_piggyback):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid2,
                'cwd': str(self.root),
                'tool_name': 'Bash',
                'tool_input': {'command': 12345},
            })
        b2 = harness.read_binding(sid2)
        self.assertIsNotNone(b2)
        self.assertIn(str(self.root.resolve()), b2['repos'])
        self.assertTrue(harness.read_session_state(sid2).get('needs_owner'))

    def test_post_tool_use_four_repos_under_lock_contention_stays_within_hook_timeout(self):
        from contextlib import contextmanager
        from qh import git_state as qh_gs
        from qh import hooks as qh_h
        from qh import session_store as qh_ss
        from qh import watch as qh_w

        repos = [
            self._make_extra_repo(f'r29_4repo_{i}', with_manifest=True, extra_files=[('f.py', 'v = 1\n')])
            for i in range(4)
        ]
        for r in repos:
            (r / 'f.py').write_text('v = 2\n', encoding='utf-8')
        patch_text = ''.join(f'*** Update File: {r / "f.py"}\n' for r in repos)

        # Case 1a: 4 repos, initial lock takes 4.0s, lock stays permanently contended -> MUST finish < 9.5s (not 10.35s!).
        sid1 = 'cx-r29-4repo-perm-contention'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid1, 'prompt': 'T2', 'cwd': str(self.folder)})
        clk = [16000.0]
        lock_calls = [0]
        orig_excl = qh_ss.exclusive

        def mono():
            return clk[0]

        @contextmanager
        def perm_contended_4repo(path, *, blocking=False, timeout=5.0):
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clk[0] += 4.0
            else:
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('lock timeout')
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        start_1 = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=perm_contended_4repo), \
             patch.object(qh_ss, 'exclusive', side_effect=perm_contended_4repo):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid1,
                'cwd': str(self.folder),
                'tool_name': 'apply_patch',
                'tool_input': patch_text,
            })
        self.assertLess(clk[0] - start_1, 9.5)

        # Case 1b: Lock frees at +8.8s (inside [arm_deadline, refresh_deadline]) -> MUST save needs_owner=True < 9.5s!
        sid1b = 'cx-r29-4repo-window-88'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid1b, 'prompt': 'T2', 'cwd': str(self.folder)})
        clk[0] = 16500.0
        lock_calls[0] = 0

        @contextmanager
        def contended_until_88(path, *, blocking=False, timeout=5.0):
            lock_calls[0] += 1
            if lock_calls[0] == 1:
                clk[0] += 4.0
            elif clk[0] < 16508.8:
                wait_need = 16508.8 - clk[0]
                if timeout < wait_need:
                    clk[0] += max(0.0, timeout)
                    raise harness.NotVerified('lock timeout')
                clk[0] = 16508.8
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        start_1b = clk[0]
        with patch.object(qh_h.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_w.time, 'monotonic', side_effect=mono), \
             patch.object(qh_h, 'exclusive', side_effect=contended_until_88), \
             patch.object(qh_ss, 'exclusive', side_effect=contended_until_88):
            harness.hook({
                'hook_event_name': 'PostToolUse',
                'session_id': sid1b,
                'cwd': str(self.folder),
                'tool_name': 'apply_patch',
                'tool_input': patch_text,
            })
        self.assertLess(clk[0] - start_1b, 9.5)
        self.assertTrue(harness.read_session_state(sid1b).get('needs_owner'))

        # Case 2: Uncontended lock AFTER arm_deadline still arms all 4 repos in 0ms via exclusive(..., timeout=0.0) LOCK_NB!
        sid2 = 'cx-r29-4repo-uncontended-after-dl'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid2, 'prompt': 'T2', 'cwd': str(self.folder)})
        clk[0] = 17000.0
        with patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono):
            for r in repos:
                self.assertTrue(qh_ss._auto_arm_repo(sid2, r, deadline=16999.0))
        b2 = harness.read_binding(sid2)
        self.assertIsNotNone(b2)
        for r in repos:
            self.assertIn(str(r.resolve()), b2['repos'])

    def test_stop_preserves_post_wait_needs_owner_and_blocks_t0_disarm_while_clearing_pre_wait(self):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # Case A: Pre-wait needs_owner is acknowledged & cleared by wait so Stop / next turn carry no stale warning.
        sid_pre = 'cx-r30-pre-wait-clear'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_pre, 'prompt': 'T2', 'cwd': str(self.root)})
        rev_pre = harness.arm(self.root, approved, sid_pre, tier='t2')
        harness.mark_turn_state(sid_pre, needs_owner=True)
        self.assertTrue(harness.read_session_state(sid_pre).get('needs_owner'))
        harness.update_binding(sid_pre, waiting=True, expected=rev_pre, reason='Quota paused')
        self.assertFalse(harness.read_session_state(sid_pre).get('needs_owner'))
        stop_pre = harness.stop({'hook_event_name': 'Stop', 'session_id': sid_pre, 'cwd': str(self.root)})
        self.assertIn('Quota paused', stop_pre.get('systemMessage', ''))
        self.assertNotIn('needs_owner', stop_pre.get('systemMessage', ''))

        # Case B (Codex): Post-wait needs_owner survives Stop, appears in systemMessage, blocks T0 disarm, and warns next turn!
        sid_cx = 'cx-r30-post-wait-needs-owner'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cx, 'prompt': 'T2', 'cwd': str(self.root)})
        rev_cx = harness.arm(self.root, approved, sid_cx, tier='t2')
        self.assertTrue(harness.read_binding(sid_cx)['explicit_arm'])
        harness.update_binding(sid_cx, waiting=True, expected=rev_cx, reason='Plan wait')
        # Subsequent PostToolUse with malformed command on unchanged tree sets needs_owner=True while preserving waiting=True.
        harness.hook({
            'hook_event_name': 'PostToolUse', 'session_id': sid_cx, 'cwd': str(self.root),
            'tool_name': 'Bash', 'tool_input': {'command': 12345},
        })
        self.assertTrue(harness.read_binding(sid_cx)['waiting'])
        self.assertTrue(harness.read_session_state(sid_cx).get('needs_owner'))
        stop_cx = harness.stop({'hook_event_name': 'Stop', 'session_id': sid_cx, 'cwd': str(self.root)})
        self.assertIn('Plan wait', stop_cx.get('systemMessage', ''))
        self.assertIn('needs_owner', stop_cx.get('systemMessage', ''))
        self.assertTrue(harness.read_session_state(sid_cx).get('needs_owner'))

        # Next turn asking T0 MUST NOT disarm active.json while post-wait needs_owner is pending, AND MUST emit warning!
        next_cx = harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cx,
            'prompt': 'T0, только опечатка в README.md', 'cwd': str(self.root),
        })
        self.assertIsNotNone(harness.read_binding(sid_cx))
        self.assertEqual(harness.read_binding(sid_cx)['tier'], 't2')
        self.assertIn('ВНИМАНИЕ', next_cx.get('hookSpecificOutput', {}).get('additionalContext', ''))

        # Case C (Antigravity): Post-wait needs_owner survives Stop ({}) and emits warning on next PreInvocation!
        sid_ag = 'ag-r30-post-wait-needs-owner'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_ag,
            'lastUserInput': 'T2', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        rev_ag = harness.arm(self.root, approved, sid_ag, tier='t2')
        harness.update_binding(sid_ag, waiting=True, expected=rev_ag, reason='AG pause')
        harness.mark_turn_state(sid_ag, needs_owner=True)
        stop_ag = harness.stop({'hookEventName': 'Stop', 'conversationId': sid_ag, 'cwd': str(self.root)})
        self.assertEqual(stop_ag, {})
        self.assertTrue(harness.read_session_state(sid_ag).get('needs_owner'))
        next_ag = harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_ag,
            'lastUserInput': 'T2: next turn', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        injected = next_ag.get('injectSteps', [{}])[0].get('systemMessage', {}).get('systemMessage', '')
        self.assertIn('ВНИМАНИЕ', injected)

    def test_stop_phase1_bounds_current_head_and_reviews_lock_by_budget_deadline(self):
        from contextlib import contextmanager
        from qh import git_state as qh_gs
        from qh import session_store as qh_ss
        from qh import stop_gate as qh_sg
        from qh import verification as qh_ver

        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        sid = 'cx-r30-stop-phase1-budget'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid, 'prompt': 'T2', 'cwd': str(self.root)})
        rev = harness.arm(self.root, approved, sid, tier='t2')
        harness.verify(self.root, approved, sid)
        self.seed_full_t2_reviews(self.root, session=sid)
        harness.finish(sid, rev)

        clk = [20000.0]

        def mono():
            return clk[0]

        orig_proof = qh_sg.current_proof_details
        orig_stat = qh_sg._tree_stat_digest
        orig_head = qh_sg._current_head
        orig_repo = qh_ver.repository
        orig_excl = qh_ss.exclusive

        # Case 1: repository() inside current_proof_details + final outcome_fn active.json lock MUST stay < 29.5s (not 32.9s!).
        seen_repo_timeouts = []
        active_lock_timeouts_c1 = []
        pre_stat_done = [False]

        def slow_pre_stat(*args, **kwargs):
            res = orig_stat(*args, **kwargs)
            if not pre_stat_done[0]:
                pre_stat_done[0] = True
                clk[0] = 20023.9
            return res

        def spy_slow_repo(cwd, *, timeout=4):
            seen_repo_timeouts.append(timeout)
            if timeout < 3.2:
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('repo timeout')
            clk[0] += 3.2
            return orig_repo(cwd, timeout=timeout)

        @contextmanager
        def contended_locks(path, *, blocking=False, timeout=5.0):
            if path.name in ('reviews.lock', 'active.json') and clk[0] >= 20023.0:
                if path.name == 'active.json':
                    active_lock_timeouts_c1.append(timeout)
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified(f'{path.name} timeout')
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        start_t = clk[0]
        with patch.object(qh_sg.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ver.time, 'monotonic', side_effect=mono), \
             patch.object(qh_sg, '_tree_stat_digest', side_effect=slow_pre_stat), \
             patch.object(qh_ver, 'repository', side_effect=spy_slow_repo), \
             patch.object(qh_ss, 'exclusive', side_effect=contended_locks):
            res = harness.stop({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': str(self.root)})
        self.assertEqual(len(seen_repo_timeouts), 1)
        self.assertLessEqual(seen_repo_timeouts[0], 0.3)
        self.assertEqual(len(active_lock_timeouts_c1), 1)
        self.assertLessEqual(active_lock_timeouts_c1[0], 4.6)
        self.assertLess(clk[0] - start_t, 29.5)
        self.assertEqual(res.get('decision'), 'block')

        # Case 2: Expired budget_deadline in current_proof_details MUST fail immediately without calling identity().
        b_cur = harness.read_binding(sid)
        clk[0] = 20500.0
        with patch.object(qh_ver.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ver, 'repository', return_value=self.root.resolve()), \
             patch.object(qh_ver, 'identity', side_effect=AssertionError('must not run identity after expiry')):
            with self.assertRaises(harness.NotVerified):
                qh_ver.current_proof_details(sid, b_cur, str(self.root.resolve()), budget_deadline=20499.9)

        # Case 3: Post-proof _current_head (L121) AND Phase-1 reviews.lock reached inside Stop MUST stay < 29.5s!
        clk[0] = 21000.0
        post_head_timeouts = []
        reviews_lock_timeouts = []
        proof_done = [False]

        def proof_to_2385(*args, **kwargs):
            res = orig_proof(*args, **kwargs)
            proof_done[0] = True
            clk[0] = 21023.85
            return res

        def spy_post_head(root, *, timeout=4):
            if proof_done[0]:
                post_head_timeouts.append(timeout)
            return orig_head(root, timeout=timeout)

        @contextmanager
        def spy_reviews_lock(path, *, blocking=False, timeout=5.0):
            if path.name == 'reviews.lock':
                reviews_lock_timeouts.append(timeout)
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('reviews.lock timeout')
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        with patch.object(qh_sg.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ver.time, 'monotonic', side_effect=mono), \
             patch.object(qh_sg, 'current_proof_details', side_effect=proof_to_2385), \
             patch.object(qh_sg, '_current_head', side_effect=spy_post_head), \
             patch.object(qh_ver, 'exclusive', side_effect=spy_reviews_lock):
            res3 = harness.stop({'hook_event_name': 'Stop', 'session_id': sid, 'cwd': str(self.root)})
        self.assertEqual(len(post_head_timeouts), 1)
        self.assertLessEqual(post_head_timeouts[0], 0.3)
        self.assertEqual(len(reviews_lock_timeouts), 1)
        self.assertLessEqual(reviews_lock_timeouts[0], 0.3)
        self.assertLess(clk[0] - 21000.0, 29.5)
        self.assertEqual(res3.get('decision'), 'block')

        # Case 4: Antigravity fullyIdle=False mark_fn + fallback outcome_fn contention MUST stay < 29.5s (not 34.0s!).
        sid_ag = 'ag-r31-idle-lock-cap'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_ag,
            'lastUserInput': 'T2', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        harness.arm(self.root, approved, sid_ag, tier='t2')
        clk[0] = 22000.0
        active_lock_timeouts_c4 = []

        def slow_detect(*args, **kwargs):
            clk[0] = 22024.0
            return []

        @contextmanager
        def slow_active_lock(path, *, blocking=False, timeout=5.0):
            if path == harness.binding_path(sid_ag) and clk[0] >= 22024.0:
                active_lock_timeouts_c4.append(timeout)
                clk[0] += max(0.0, timeout)
                raise harness.NotVerified('active.json timeout')
            with orig_excl(path, blocking=blocking, timeout=timeout) as fd:
                yield fd

        with patch.object(qh_sg.time, 'monotonic', side_effect=mono), \
             patch.object(qh_gs.time, 'monotonic', side_effect=mono), \
             patch.object(qh_ss.time, 'monotonic', side_effect=mono), \
             patch.object(qh_sg, '_detect_dirty_watched_repos', side_effect=slow_detect), \
             patch.object(qh_ss, 'exclusive', side_effect=slow_active_lock):
            harness.stop({
                'hookEventName': 'Stop', 'conversationId': sid_ag,
                'cwd': str(self.root), 'fullyIdle': False,
            })
        self.assertEqual(len(active_lock_timeouts_c4), 2)
        self.assertLessEqual(active_lock_timeouts_c4[0], 4.6)
        self.assertEqual(active_lock_timeouts_c4[1], 0.0)
        self.assertLess(clk[0] - 22000.0, 29.5)

    def test_t0_disarm_blocked_by_needs_owner_on_weak_binding_and_pre_wait_explicit_arm(self):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # Case 1: Weak binding (explicit_arm=False, created_with_tier=None) + active needs_owner MUST NOT disarm on T0!
        sid_w = 'cx-r31-weak-needs-owner-t0'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_w, 'prompt': 'поправь README', 'cwd': str(self.root)})
        readme = self.root / 'README.md'
        readme.write_text('typo fixed\n', encoding='utf-8')
        harness.hook({
            'hook_event_name': 'PostToolUse', 'session_id': sid_w, 'cwd': str(self.root),
            'tool_name': 'Write', 'tool_input': {'file_path': str(readme)},
        })
        bw = harness.read_binding(sid_w)
        self.assertIsNotNone(bw)
        self.assertFalse(bw['explicit_arm'])
        self.assertIsNone(bw['created_with_tier'])
        harness.update_binding(sid_w, waiting=True, expected=bw['revision'], reason='pause')
        harness.mark_turn_state(sid_w, needs_owner=True)
        harness.stop({'hook_event_name': 'Stop', 'session_id': sid_w, 'cwd': str(self.root)})
        self.assertTrue(harness.read_session_state(sid_w).get('needs_owner'))

        harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': sid_w,
            'prompt': 'T0, только опечатка в README.md', 'cwd': str(self.root),
        })
        self.assertIsNotNone(harness.read_binding(sid_w))
        self.assertEqual(harness.read_binding(sid_w)['tier'], 't2')

        # Case 2: Pre-wait needs_owner on explicit_arm=True (both created_with_tier='t2' and None) MUST NOT disarm on T0!
        for tag, init_prompt in [('t2-tier', 'T2'), ('none-tier', 'посмотри проект')]:
            sid_p = f'cx-r31-prewait-explicit-{tag}'
            harness.hook({
                'hook_event_name': 'UserPromptSubmit', 'session_id': sid_p,
                'prompt': init_prompt, 'cwd': str(self.root),
            })
            rev_p = harness.arm(self.root, approved, sid_p)
            self.assertTrue(harness.read_binding(sid_p)['explicit_arm'])
            harness.mark_turn_state(sid_p, needs_owner=True)
            harness.update_binding(sid_p, waiting=True, expected=rev_p, reason='blocked')
            harness.stop({'hook_event_name': 'Stop', 'session_id': sid_p, 'cwd': str(self.root)})
            harness.hook({
                'hook_event_name': 'UserPromptSubmit', 'session_id': sid_p,
                'prompt': 'T0, только README.md', 'cwd': str(self.root),
            })
            self.assertIsNotNone(harness.read_binding(sid_p), msg=tag)
            self.assertEqual(harness.read_binding(sid_p)['tier'], 't2', msg=tag)

    def test_pre_invocation_enospc_on_active_json_preserves_needs_owner_warning(self):
        import errno
        from qh import session_store as qh_ss

        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        sid = 'ag-r31-enospc-needs-owner'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid,
            'lastUserInput': 'T2', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        rev = harness.arm(self.root, approved, sid, tier='t2')
        harness.update_binding(sid, waiting=True, expected=rev, reason='plan')
        harness.mark_turn_state(sid, needs_owner=True)
        harness.stop({'hookEventName': 'Stop', 'conversationId': sid, 'cwd': str(self.root)})
        self.assertTrue(harness.read_session_state(sid).get('needs_owner'))

        orig_write = qh_ss.write_record
        enospc_once = [True]

        def fail_active_once(p, rec, **kw):
            if enospc_once[0] and p == harness.binding_path(sid):
                enospc_once[0] = False
                raise OSError(errno.ENOSPC, 'No space left on device')
            return orig_write(p, rec, **kw)

        with patch.object(qh_ss, 'write_record', side_effect=fail_active_once):
            with self.assertRaises(OSError):
                harness.hook({
                    'hookEventName': 'PreInvocation', 'conversationId': sid,
                    'lastUserInput': 'продолжай', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
                })
        # Because _update_binding_locked runs BEFORE write_session_state, needs_owner=True is STILL intact on disk!
        self.assertTrue(harness.read_session_state(sid).get('needs_owner'))
        self.assertTrue(harness.read_binding(sid)['waiting'])

        # Retrying PreInvocation after disk space returns MUST still deliver the owner warning AND block T0 disarm!
        res_retry = harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid,
            'lastUserInput': 'T0, только опечатка в README.md', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        injected = res_retry.get('injectSteps', [{}])[0].get('systemMessage', {}).get('systemMessage', '')
        self.assertIn('ВНИМАНИЕ', injected)
        self.assertIsNotNone(harness.read_binding(sid))
        self.assertFalse(harness.read_binding(sid)['waiting'])

    def test_r32_needs_owner_locks_binding_on_auto_arm_arm_and_pre_invocation(self):
        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        # Subcase A: Piggyback PostToolUse auto-arm with overflow (zero error injection!) MUST lock binding against T0!
        sid_a = 'cx-r32-auto-arm-piggyback-lock'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_a, 'prompt': 'поправь README', 'cwd': str(self.root)})
        readme = self.root / 'README.md'
        readme.write_text('typo fixed a\n', encoding='utf-8')
        overflow_cmd = 'touch README.md ' + ' '.join(f'/nonexistent_r32_dir/f{i}' for i in range(40))
        harness.hook({
            'hook_event_name': 'PostToolUse', 'session_id': sid_a, 'cwd': str(self.root),
            'tool_name': 'Bash', 'tool_input': {'command': overflow_cmd},
        })
        ba = harness.read_binding(sid_a)
        self.assertIsNotNone(ba)
        self.assertFalse(ba['explicit_arm'])
        self.assertEqual(ba['created_with_tier'], 't2')
        self.assertTrue(harness.read_session_state(sid_a).get('needs_owner'))
        # Turn 1 interrupted before Stop -> Turn 2 without tier clears needs_owner -> Turn 3 T0 MUST NOT disarm!
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_a, 'prompt': 'продолжай', 'cwd': str(self.root)})
        self.assertFalse(harness.read_session_state(sid_a).get('needs_owner'))
        harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': sid_a,
            'prompt': 'T0, только опечатка в README.md', 'cwd': str(self.root),
        })
        self.assertIsNotNone(harness.read_binding(sid_a))
        self.assertEqual(harness.read_binding(sid_a)['tier'], 't2')

        # Subcase B: arm() on clean repo while needs_owner=True MUST lock binding so later wait + T0 cannot disarm!
        readme.unlink(missing_ok=True)
        sid_b = 'cx-r32-arm-while-needs-owner'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_b, 'prompt': 'T2', 'cwd': str(self.root)})
        harness.hook({
            'hook_event_name': 'PostToolUse', 'session_id': sid_b, 'cwd': str(self.root),
            'tool_name': 'Bash', 'tool_input': {'command': 12345},
        })
        self.assertTrue(harness.read_session_state(sid_b).get('needs_owner'))
        rev_b = harness.arm(self.root, approved, sid_b, tier='t2')
        self.assertFalse(harness.read_binding(sid_b)['explicit_arm'])
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_b, 'prompt': 'продолжай', 'cwd': str(self.root)})
        rev_b2 = harness.read_binding(sid_b)['revision']
        harness.update_binding(sid_b, waiting=True, expected=rev_b2, reason='plan')
        harness.hook({
            'hook_event_name': 'UserPromptSubmit', 'session_id': sid_b,
            'prompt': 'T0, только README.md', 'cwd': str(self.root),
        })
        self.assertIsNotNone(harness.read_binding(sid_b))
        self.assertEqual(harness.read_binding(sid_b)['tier'], 't2')
        self.assertNotEqual(rev_b, rev_b2)

        # Subcase C: PreInvocation clearing needs_owner on an already-weak binding MUST lock active.json before saving!
        sid_c = 'ag-r32-preinv-locks-weak'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_c,
            'lastUserInput': 'поправь README', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        readme.write_text('typo fixed c\n', encoding='utf-8')
        harness.hook({
            'hookEventName': 'PostToolUse', 'conversationId': sid_c, 'cwd': str(self.root),
            'toolCall': {'name': 'write_file', 'args': {'Path': str(readme)}},
        })
        self.assertIsNotNone(harness.read_binding(sid_c))
        self.assertIsNone(harness.read_binding(sid_c)['created_with_tier'])
        st_c = harness.read_session_state(sid_c)
        st_c['needs_owner'] = True
        harness.write_session_state(sid_c, st_c)
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_c,
            'lastUserInput': 'продолжай', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        self.assertEqual(harness.read_binding(sid_c)['created_with_tier'], 't2')
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid_c,
            'lastUserInput': 'T0, только опечатка в README.md', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        self.assertIsNotNone(harness.read_binding(sid_c))

    def test_r32_split_write_enospc_on_session_json_blocks_stop_even_at_max_blocks(self):
        import errno
        from qh import hooks as qh_hooks

        approved = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        sid = 'ag-r32-split-write-session-enospc'
        harness.hook({
            'hookEventName': 'PreInvocation', 'conversationId': sid,
            'lastUserInput': 'T2 шаг 1', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
        })
        rev1 = harness.arm(self.root, approved, sid, tier='t2')
        harness.update_binding(sid, waiting=True, expected=rev1, reason='plan')
        st1 = harness.read_session_state(sid)
        st1['stop_blocks'] = harness.MAX_STOP_BLOCKS
        st1['turn_closed'] = True
        st1['needs_owner'] = True
        harness.write_session_state(sid, st1)

        orig_write_state = qh_hooks.write_session_state
        fail_once = [True]

        def fail_state_enospc(s, st):
            if fail_once[0] and s == sid:
                fail_once[0] = False
                raise OSError(errno.ENOSPC, 'No space left on device')
            return orig_write_state(s, st)

        with patch.object(qh_hooks, 'write_session_state', side_effect=fail_state_enospc):
            with self.assertRaises(OSError):
                harness.hook({
                    'hookEventName': 'PreInvocation', 'conversationId': sid,
                    'lastUserInput': 'продолжай шаг 2', 'cwd': str(self.root), 'workspacePaths': [str(self.root)],
                })

        # active.json moved to prompt 2 with waiting=False, while session.json still lags on prompt 1 at MAX_STOP_BLOCKS!
        b_split = harness.read_binding(sid)
        self.assertFalse(b_split['waiting'])
        self.assertEqual(b_split['prompt_hash'], harness.sha('продолжай шаг 2'.encode()))
        self.assertNotEqual(harness.read_session_state(sid)['prompt_hash'], b_split['prompt_hash'])

        # Stop for prompt 2 MUST block (decision='continue'), NOT return {} as stale or consume Turn 1 stop_blocks!
        res_stop = harness.stop({
            'hookEventName': 'Stop', 'conversationId': sid,
            'lastUserInput': 'продолжай шаг 2', 'cwd': str(self.root),
        })
        self.assertEqual(res_stop.get('decision'), 'continue')
        self.assertEqual(harness.read_session_state(sid)['stop_blocks'], harness.MAX_STOP_BLOCKS)
        self.assertTrue(harness.read_session_state(sid)['needs_owner'])

        # Genuinely stale Stop from an unrelated old prompt still returns {}!
        self.assertEqual(
            harness.stop({
                'hookEventName': 'Stop', 'conversationId': sid,
                'lastUserInput': 'совсем старый запрос', 'cwd': str(self.root),
            }),
            {},
        )

        # Explicitly pausing via wait on the new revision MUST allow Stop to exit cleanly!
        harness.update_binding(sid, waiting=True, expected=b_split['revision'], reason='disk full')
        self.assertEqual(
            harness.stop({
                'hookEventName': 'Stop', 'conversationId': sid,
                'lastUserInput': 'продолжай шаг 2', 'cwd': str(self.root),
            }),
            {},
        )

        # Codex UserPromptSubmit split-write: active.json updated with prompt 2 while session.json lags -> Stop blocks!
        sid_cx = 'cx-r32-split-write-session-enospc'
        harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cx, 'prompt': 'T2 шаг 1', 'cwd': str(self.root)})
        harness.arm(self.root, approved, sid_cx, tier='t2')
        fail_cx = [True]

        def fail_cx_enospc(s, st):
            if fail_cx[0] and s == sid_cx:
                fail_cx[0] = False
                raise OSError(errno.ENOSPC, 'No space left on device')
            return orig_write_state(s, st)

        with patch.object(qh_hooks, 'write_session_state', side_effect=fail_cx_enospc):
            with self.assertRaises(OSError):
                harness.hook({'hook_event_name': 'UserPromptSubmit', 'session_id': sid_cx, 'prompt': 'шаг 2 codex', 'cwd': str(self.root)})
        res_cx = harness.stop({'hook_event_name': 'Stop', 'session_id': sid_cx, 'prompt': 'шаг 2 codex', 'cwd': str(self.root)})
        self.assertEqual(res_cx.get('decision'), 'block')

    def test_r32_check_reviews_enforces_deadline_across_receipts_reports_and_inflight(self):
        from qh import verification as qh_ver

        sid = 'cx-r32-review-deadline'
        wt = harness.fingerprint(self.root)
        rdir = harness.reviews_directory(self.root, wt)
        rdir.mkdir(parents=True, exist_ok=True)
        # Create 12 valid receipts with reports so scanning all of them would far exceed the deadline.
        big_report_body = ('review body line\n' * 12000 + 'VERDICT: CLEAN\n').encode()
        big_rec = None
        for idx in range(12):
            rep = self.root.parent / f'r32-rep-{idx}.md'
            log = self.root.parent / f'r32-log-{idx}.log'
            body = big_report_body if idx == 0 else f'ok {idx}\nVERDICT: CLEAN\n'.encode()
            rep.write_bytes(body)
            log.write_text('log\n', encoding='utf-8')
            rec = {
                'version': 1,
                'timestamp': time.time(),
                'started_at': time.time() - 1.0,
                'repo_root': str(self.root.resolve()),
                'worktree': wt,
                'tier': 't2',
                'stage': 'code',
                'mode': 'repo-readonly',
                'wrapper': 'codex-review',
                'model': f'gpt-6.2-astra-{idx}',
                'base_model': f'gpt-6.2-astra-{idx}',
                'provider_family': 'openai',
                'verdict': 'CLEAN',
                'session': sid,
                'run_id': f'run-{idx}',
                'report_path': str(rep),
                'log_path': str(log),
                'report_sha256': harness.sha(body),
                'packet_sha256': 'a' * 64,
            }
            if idx == 0:
                big_rec = rec
            (rdir / f'17000000{idx:02d}-r{idx}.json').write_text(json.dumps(rec), encoding='utf-8')

        # Subcase A: Receipt loop MUST abort as soon as deadline expires (both reviews_locked=False and True).
        orig_read_ctrl = qh_ver.read_control
        for locked_flag in (False, True):
            clk = [10023.80]
            reads = [0]

            def slow_read_ctrl(p, _clk=clk, _reads=reads):
                _reads[0] += 1
                _clk[0] += 0.15
                return orig_read_ctrl(p)

            with patch.object(qh_ver.time, 'monotonic', side_effect=lambda _clk=clk: _clk[0]), \
                 patch.object(qh_ver, 'read_control', side_effect=slow_read_ctrl):
                with self.assertRaises(harness.NotVerified) as ctx_a:
                    qh_ver.check_reviews(
                        self.root.resolve(), wt, 't2', ('google',),
                        expected_session=sid, reviews_locked=locked_flag, deadline=10024.0,
                    )
            self.assertIn('бюджет времени', str(ctx_a.exception), msg=f'locked={locked_flag}')
            self.assertLessEqual(reads[0], 3, msg=f'locked={locked_flag}')
            self.assertLess(clk[0], 10024.5, msg=f'locked={locked_flag}')

        # Subcase B: Chunked report read MUST abort mid-file when deadline expires between 64 KiB chunks.
        clk_b = [10123.90]
        chunks_read = [0]
        orig_fdopen = qh_ver.os.fdopen

        class _SlowStream:
            def __init__(self, real):
                self._real = real

            def fileno(self):
                return self._real.fileno()

            def read(self, n=-1):
                chunks_read[0] += 1
                clk_b[0] += 0.08
                return self._real.read(n)

            def __enter__(self):
                self._real.__enter__()
                return self

            def __exit__(self, *args):
                return self._real.__exit__(*args)

        with patch.object(qh_ver.time, 'monotonic', side_effect=lambda: clk_b[0]), \
             patch.object(qh_ver.os, 'fdopen', side_effect=lambda fd, mode='rb': _SlowStream(orig_fdopen(fd, mode))):
            with self.assertRaises(harness.NotVerified) as ctx_b:
                qh_ver._read_valid_receipt_report(big_rec, deadline=10124.0)
        self.assertIn('бюджет времени', str(ctx_b.exception))
        self.assertLessEqual(chunks_read[0], 2)

        # Subcase C: _check_inflight_reviews MUST abort on expired deadline without leaking open fds.
        for idx in range(6):
            mp = rdir / f'inflight-test-{idx}.lock'
            mp.write_text(json.dumps({
                'status': '1', 'stage': 'code', 'session': sid, 'run_id': f'run-inf-{idx}',
                'report_path': str(self.root.parent / f'missing-{idx}.md'),
                'provider_family': 'openai', 'base_model': 'gpt-6.2-astra', 'tier': 't2',
                'packet_sha256': 'b' * 64, 'acceptance_sha256': '',
            }), encoding='utf-8')
        clk_c = [10223.95]
        orig_tmp_exists = qh_ver._report_or_preserved_temp_exists
        checked_inf = [0]

        def slow_tmp_exists(rp, *, deadline=None):
            checked_inf[0] += 1
            clk_c[0] += 0.10
            return orig_tmp_exists(rp, deadline=deadline)

        fds_before = len(os.listdir('/proc/self/fd'))
        with patch.object(qh_ver.time, 'monotonic', side_effect=lambda: clk_c[0]), \
             patch.object(qh_ver, '_report_or_preserved_temp_exists', side_effect=slow_tmp_exists):
            with self.assertRaises(harness.NotVerified) as ctx_c:
                qh_ver._check_inflight_reviews(rdir, wt[:12], expected_session=sid, deadline=10224.0)
        self.assertIn('бюджет времени', str(ctx_c.exception))
        self.assertEqual(checked_inf[0], 1)
        self.assertEqual(len(os.listdir('/proc/self/fd')), fds_before)


if __name__ == '__main__':
    unittest.main()
