"""仅供进程/容器测试：真实 HTTP 协议的 IM 与流式模型模拟器。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit


def sample_messages():
    """固定文本方便独立复算；它不是实际业务验收语料。"""
    return [{'id': i, 'created_at': '2026-11-20T02:00:00Z', 'sender_id': 7,
             'message_type': 'text', 'content': '设备报警需要处理' if i % 2 else '建议开展巡检'} for i in range(1, 31)]


def serve(port: int):
    calls = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, value, content_type='application/json'):
            data = value.encode('utf8') if isinstance(value, str) else json.dumps(value, ensure_ascii=False).encode('utf8')
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 取消测试会主动断开模型流。

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/health':
                return self.reply(200, {'ok': True, 'provenance': 'protocol-simulator'})
            if url.path == '/calls':
                with lock:
                    return self.reply(200, list(calls))
            if self.headers.get('Authorization') != 'Bearer test-token':
                return self.reply(401, {'error': 'unauthorized'})
            with lock:
                calls.append({'kind': 'im', 'path': self.path})
            if url.path == '/conversations/42':
                return self.reply(200, {'type': 'group', 'members': [{'user_id': 7, 'nickname': '测试成员'}]})
            if url.path == '/conversations/42/messages':
                params = parse_qs(url.query)
                before = int(params.get('before_id', ['100000'])[0])
                remaining = [m for m in sample_messages() if m['id'] < before]
                size = int(params.get('page_size', ['100'])[0])
                return self.reply(200, {'items': remaining[-size:], 'has_more': len(remaining) > size})
            return self.reply(404, {'error': 'not_found'})

        def do_POST(self):
            if urlsplit(self.path).path != '/v1/chat/completions':
                return self.reply(404, {})
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            messages = body['messages']
            with lock:
                calls.append({'kind': 'model', 'messages': messages})
            if body.get('model') == 'delayed-model':
                time.sleep(2)
            system, prompt = messages[0]['content'], messages[-1]['content']
            if '分类器' in system:
                rows = json.JSONDecoder().raw_decode(prompt.split('消息：', 1)[1].lstrip())[0]
                allowed = json.JSONDecoder().raw_decode(prompt.split('允许类别：', 1)[1].lstrip())[0]
                answer = json.dumps({'assignments': [{'message_ref': row['message_ref'],
                    'category': allowed[0] if '报警' in row['text'] else allowed[1]} for row in rows]}, ensure_ascii=False)
            elif '报告撰写人' in system:
                answer = '## 总结\n设备报警需要跟进。\n## 汇报要点\n建议落实巡检。\n引用: [m1]'
            else:
                answer = '依赖暂时不可用，请检查配置后重试。'
            chunk = {'id': 'test-completion', 'object': 'chat.completion.chunk', 'created': 1,
                     'model': body['model'], 'choices': [{'index': 0, 'delta': {'content': answer}, 'finish_reason': None}]}
            final = {**chunk, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20}}
            self.reply(200, 'data: '+json.dumps(chunk, ensure_ascii=False)+'\n\n' +
                       'data: '+json.dumps(final, ensure_ascii=False)+'\n\ndata: [DONE]\n\n', 'text/event-stream')

    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    serve(parser.parse_args().port)
