"""Wire-level regression tests. No CLI login or external model calls."""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from gemini_girl.antigravity import native_media
from gemini_girl.antigravity.model_registry import ModelRegistry
from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.image_gen import ImageGenerationService
from gemini_girl.core.models import ImageAttachment
from gemini_girl.sidecar_bridge import call_antigravity_conversation_service


AGENT = r'''
import json, sys
from pathlib import Path
mode, pixels = sys.argv[1:]
sid = 'session-1'
switched = False
for line in sys.stdin.buffer:
    m = json.loads(line)
    method = m['method']
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {'promptCapabilities': {'image': mode != 'no-vision'}}}
    elif method == 'session/new':
        assert Path(m['params']['cwd']) == Path.cwd()
        result = {'sessionId': sid, 'configOptions': [{'id': 'model', 'category': 'model', 'currentValue': 'other', 'options': [{'value':'neon'}]}]}
    elif method == 'session/set_config_option':
        assert m['params']['value'] == 'neon'
        switched = True
        result = {}
    else:
        assert switched and method == 'session/prompt'
        blocks = m['params']['prompt']
        assert blocks[0]['type'] == 'text'
        if mode == 'vision':
            assert blocks[1] == {'type':'image','mimeType':'image/png','data':pixels}
            content = {'type':'text','text':'42'}
        elif mode == 'inline':
            content = {'type':'image','mimeType':'image/png','data':pixels}
        elif mode == 'permission':
            print(json.dumps({'id':'p','method':'session/request_permission','params':{'sessionId':sid}}),flush=True)
            continue
        else:
            import base64
            if mode == 'file': Path('result.png').write_bytes(base64.b64decode(pixels))
            content = {'type':'text','text':'finished'}
        print(json.dumps({'method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':content}}}),flush=True)
        result = {'stopReason':'end_turn'}
    print(json.dumps({'id':m['id'],'result':result}),flush=True)
'''


class TestNativeMedia(unittest.IsolatedAsyncioTestCase):
    async def run_agent(self, mode):
        real_spawn = asyncio.create_subprocess_exec
        buf = BytesIO()
        Image.new('RGB', (8, 5)).save(buf, 'PNG')
        pixels = base64.b64encode(buf.getvalue()).decode()
        drawing = mode not in ('vision', 'no-vision')
        workspace = None
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory, 'fake.py')
            fake.write_text(AGENT, encoding='utf-8')

            async def launch(binary, command, agent_flag, name, sandbox, **kwargs):
                nonlocal workspace
                self.assertEqual((command, agent_flag, sandbox), ('acp', '--agent', '--sandbox'))
                workspace = kwargs['cwd']
                policy = (workspace / '.agents' / 'agents' / (name + '.md')).read_text('utf8')
                self.assertIn('tools: [generate_image]' if drawing else 'tools: []', policy)
                return await real_spawn(sys.executable, str(fake), mode, pixels, **kwargs)

            with patch.dict('os.environ', ANTIGRAVITY_CLI_PATH='fake'), patch.object(asyncio, 'create_subprocess_exec', launch):
                try:
                    if drawing:
                        return await native_media.draw('neon', 'low', 'draw', '512x512'), buf.getvalue()
                    return await native_media.describe('neon', 'low', [ImageAttachment('image/png', pixels)], 'read'), '42'
                finally:
                    self.assertFalse(workspace.exists())

    async def test_model_selection_and_image_transport(self):
        for case in ('vision', 'inline', 'file'):
            with self.subTest(case=case):
                actual, expected = await self.run_agent(case)
                self.assertEqual(actual, expected)

    async def test_failures_do_not_return_fake_success(self):
        for case, error in [('no-vision', '图片输入能力'), ('no-output', '没有返回图片'), ('permission', '拒绝')]:
            with self.subTest(case=case), self.assertRaisesRegex(native_media.NativeMediaError, error):
                await self.run_agent(case)

    async def test_sidecar_vision_writes_temp_image_and_cleans_up(self):
        buf = BytesIO()
        Image.new('RGB', (8, 8), 'green').save(buf, 'JPEG')
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        captured_prompts = []
        observed_paths = []
        cid = '11111111-1111-4111-8111-111111111111'

        with tempfile.TemporaryDirectory() as app_data:
            async def create_conv(request):
                body = await request.json()
                text = body['prompt'][0]['text']
                captured_prompts.append(text)
                m = re.search(r'- (.+image_0\.jpg)', text)
                self.assertIsNotNone(m)
                p = Path(m.group(1).strip())
                observed_paths.append(p)
                self.assertTrue(p.is_file())
                logs = Path(app_data) / 'brain' / cid / '.system_generated' / 'logs'
                logs.mkdir(parents=True, exist_ok=True)
                (logs / 'transcript.jsonl').write_text(
                    json.dumps({'type': 'PLANNER_RESPONSE', 'content': '绿色图片'}) + '\n',
                    encoding='utf-8',
                )
                return web.json_response({'conversation': {'id': cid, 'state': {'runState': 'RUN_STATE_IDLE'}}})

            async def ok_noop(_request):
                return web.json_response({})

            app = web.Application()
            app.router.add_post('/product.v1.ConversationService/CreateConversation', create_conv)
            app.router.add_post('/product.v1.ConversationService/UpdateConversation', ok_noop)
            app.router.add_post('/product.v1.ConversationService/DeleteConversation', ok_noop)

            async with TestServer(app) as srv, aiohttp.ClientSession() as sess:
                res = await call_antigravity_conversation_service(
                    sess,
                    ls_address=f'{srv.host}:{srv.port}',
                    csrf_token='tok',
                    app_data_dir=app_data,
                    prompt_text='这是什么颜色',
                    model_id='gemini-4-hydrogen-low',
                    images=[{'mime_type': 'image/jpeg', 'base64_data': b64}],
                    delete_after=True,
                )
            self.assertEqual(res['text'], '绿色图片')
            self.assertFalse(observed_paths[0].exists())

    async def test_sidecar_draw_extracts_result_image_before_delete(self):
        buf = BytesIO()
        Image.new('RGB', (10, 10), 'blue').save(buf, 'PNG')
        png_bytes = buf.getvalue()
        cid = '22222222-2222-4222-8222-222222222222'
        deleted = False

        with tempfile.TemporaryDirectory() as app_data:
            async def create_conv(request):
                body = await request.json()
                text = body['prompt'][0]['text']
                m = re.search(r'保存或复制到以下路径再回复：(.+)$', text)
                self.assertIsNotNone(m)
                out_file = Path(m.group(1).strip())
                out_file.write_bytes(png_bytes)
                logs = Path(app_data) / 'brain' / cid / '.system_generated' / 'logs'
                logs.mkdir(parents=True, exist_ok=True)
                (logs / 'transcript.jsonl').write_text(
                    json.dumps({'type': 'PLANNER_RESPONSE', 'content': '已生成'}) + '\n',
                    encoding='utf-8',
                )
                return web.json_response({'conversation': {'id': cid, 'state': {'runState': 'RUN_STATE_IDLE'}}})

            async def delete_conv(_request):
                nonlocal deleted
                deleted = True
                return web.json_response({})

            async def ok_noop(_request):
                return web.json_response({})

            app = web.Application()
            app.router.add_post('/product.v1.ConversationService/CreateConversation', create_conv)
            app.router.add_post('/product.v1.ConversationService/UpdateConversation', ok_noop)
            app.router.add_post('/product.v1.ConversationService/DeleteConversation', delete_conv)

            async with TestServer(app) as srv, aiohttp.ClientSession() as sess:
                res = await call_antigravity_conversation_service(
                    sess,
                    ls_address=f'{srv.host}:{srv.port}',
                    csrf_token='tok',
                    app_data_dir=app_data,
                    prompt_text='画一只猫',
                    model_id='gemini-4-hydrogen-low',
                    extract_image=True,
                    delete_after=True,
                )
            self.assertTrue(deleted)
            self.assertIsNotNone(res['image'])
            self.assertEqual(base64.b64decode(res['image']['base64_data']), png_bytes)

    async def test_image_gen_prefers_sidecar_before_cli(self):
        buf = BytesIO()
        Image.new('RGB', (12, 8), 'purple').save(buf, 'PNG')
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')

        async def handle_chat(request):
            body = await request.json()
            self.assertTrue(body.get('extract_image'))
            return web.json_response({
                'ok': True,
                'text': '已生成',
                'image': {'mime_type': 'image/png', 'base64_data': b64},
            })

        app = web.Application()
        app.router.add_post('/chat', handle_chat)

        async with TestServer(app) as srv:
            with tempfile.TemporaryDirectory() as tmp_dir:
                cfg = AppConfigManager(Path(tmp_dir))
                cfg.update_section('antigravity', {'connection_mode': 'auto'})
                (cfg.data_dir / 'sidecar_state.json').write_text(
                    json.dumps({
                        'ls_ready': True,
                        'bridge_url': f'http://{srv.host}:{srv.port}',
                        'bridge_token': 'tok',
                    }),
                    encoding='utf-8',
                )
                reg = ModelRegistry(cfg)
                svc = ImageGenerationService(cfg, reg)
                with patch('gemini_girl.antigravity.native_media.draw', new_callable=AsyncMock) as cli_draw:
                    att = await svc.generate_image('a purple star', size='512x512')
                self.assertEqual((att.width, att.height), (12, 8))
                cli_draw.assert_not_awaited()
