import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
from task_plans import validate, PlanError
from blender_scene import scene_data, EXAMPLE
import json


class CodexMediaTests(unittest.TestCase):
    def test_scope(self):
        for action in ('shell','full-access', None):
            with self.assertRaises(PlanError):
                validate(dict(kind='codex',action=action,text='test'))
        with self.assertRaises(PlanError):
            validate(dict(kind='workflow',steps=[dict(kind='codex',action='media-workspace',text='test')]))

    def test_shell_is_opt_in(self):
        with tempfile.TemporaryDirectory() as d, patch.object(agent, 'ROOT', Path(d).resolve()), patch.object(agent.subprocess,'Popen') as popen:
            (Path(d).resolve()/'tmp').mkdir()
            (Path(d).resolve()/'workspace').mkdir()
            proc=popen.return_value.__enter__.return_value
            proc.returncode=0
            def fake(*args,**kwargs):
                cmd=popen.call_args.args[0]
                Path(cmd[cmd.index('--output-last-message')+1]).write_text('ok')
                return None,b''
            proc.communicate.side_effect=fake
            for media in (False,True):
                result=agent.run_codex({'kind':'codex','text':'test',**({'action':'media-workspace'} if media else {})})
                cmd=popen.call_args.args[0]
                self.assertEqual(cmd[cmd.index('--sandbox')+1],'workspace-write' if media else 'read-only')
                self.assertEqual(cmd[cmd.index('shell_tool')-1],'--enable' if media else '--disable')
                if media:
                    self.assertIn('sandbox_workspace_write.network_access=false',cmd)
                    self.assertEqual(Path(result['workspace']).parent,Path(d).resolve()/'workspace/codex-media')
                else:
                    self.assertNotIn('workspace',result)

    def test_engines(self):
        for engine in ['cycles','eevee','webgpu']:
            self.assertEqual(scene_data(json.dumps(dict(EXAMPLE,engine=engine)))['engine'],engine)
        with self.assertRaises(ValueError):
            scene_data(json.dumps(dict(EXAMPLE,engine='other')))

    def test_render_retention(self):
        from media_runtime import render_directory
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'tmp').mkdir()
            with self.assertRaisesRegex(RuntimeError,'未完成工程'):
                with render_directory(root) as tmp:
                    (Path(tmp)/'frame_0001.png').write_bytes(b'test')
                    raise TimeoutError('timeout')
            self.assertEqual(len(list(root.glob('media/projects/partial-*/frame_0001.png'))),1)
            with render_directory(root) as tmp:
                (Path(tmp)/'project.blend').touch()
            self.assertFalse(Path(tmp).exists())

    def test_final_export(self):
        import hashlib
        import mp4_return
        with tempfile.TemporaryDirectory() as d, patch.object(agent, 'ROOT', Path(d)):
            workspace = Path(d)/'workspace'
            job = workspace/'codex-media/job-example'
            job.mkdir(parents=True)
            out = workspace/'outbox'
            out.mkdir()
            self.assertEqual(agent.stage_final_mp4(job), {})
            (job/'output').mkdir()
            src = job/'output/final.mp4'
            src.write_bytes(b'bad')
            with self.assertRaises(ValueError):
                agent.stage_final_mp4(job)
            data = b'0000ftyp' + bytes(1024)
            src.write_bytes(data)
            args = agent.stage_final_mp4(job)['return_mp4']
            self.assertEqual(args['sha256'], hashlib.sha256(data).hexdigest())
            mp4_return.read(workspace, 'return_mp4', args)
            with self.assertRaises(FileExistsError):
                agent.stage_final_mp4(job)
            self.assertEqual(list(out.iterdir()), [out/args['filename']])
            src.unlink()
            src.symlink_to(out/args['filename'])
            with self.assertRaises(OSError):
                agent.stage_final_mp4(job)
            src.unlink()
            src.parent.rmdir()
            src.parent.symlink_to(out)
            with self.assertRaises(OSError):
                agent.stage_final_mp4(job)
