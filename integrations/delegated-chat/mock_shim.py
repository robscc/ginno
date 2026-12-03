#!/usr/bin/env python3
"""Ginno 代聊 shim v1 协议样例。仅本地 SQLite，无网络。"""
import argparse
import json
import sqlite3
import sys


BINDING = 'demo:chat-01'
CAPS = {'typing': True, 'replay': True, 'send_lookup': True,
        'send_idempotency': True, 'self_events': True}


class ProtocolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def wire(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def string(params, key):
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError('INVALID_ARGUMENT', '缺少非空字段 ' + key)
    return value


class Shim:
    def __init__(self, db_path):
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS events (
                cursor INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS mock_remote (
                remote_id INTEGER PRIMARY KEY, send_key TEXT UNIQUE NOT NULL,
                binding_ref TEXT NOT NULL, text TEXT NOT NULL);
        ''')
        self.negotiated = False
        self.listening = False
        self.acked = 0
        self.sent_cursor = 0

    def head(self):
        return self.db.execute('SELECT COALESCE(MAX(cursor), 0) FROM events').fetchone()[0]

    def events_after(self, cursor):
        rows = self.db.execute('SELECT * FROM events WHERE cursor > ? ORDER BY cursor', (cursor,))
        return [{'type': 'event', 'name': r['name'], 'binding_ref': BINDING,
                 'cursor': r['cursor'], 'event_id': r['event_id'], 'data': json.loads(r['data'])}
                for r in rows]

    def control(self, name, data):
        return {'type': 'event', 'name': name, 'binding_ref': BINDING, 'data': data}

    def append(self, event_id, name, data):
        raw = wire(data)
        row = self.db.execute('SELECT name, data FROM events WHERE event_id=?', (event_id,)).fetchone()
        if row:
            if row['name'] != name or json.loads(row['data']) != data:
                raise ProtocolError('EVENT_CONFLICT', '同一事件 ID 携带了不同内容')
            return
        self.db.execute('INSERT INTO events(event_id,name,data) VALUES (?,?,?)', (event_id, name, raw))

    def request(self, method, p):
        if method == 'hello':
            versions = p.get('versions')
            if not isinstance(versions, list) or not any(type(v) is int and v == 1 for v in versions):
                raise ProtocolError('INCOMPATIBLE_VERSION', '支持协议版本 1')
            self.negotiated = True
            return {'version': 1, 'capabilities': CAPS}, []
        if not self.negotiated:
            raise ProtocolError('NOT_READY', '请先发送 hello')
        if method == 'bindings.list':
            return {'bindings': [{'binding_ref': BINDING, 'account_label': '演示账号',
                                  'peer_label': '王宁'}]}, []
        if p.get('binding_ref') != BINDING:
            raise ProtocolError('UNKNOWN_BINDING', '对话绑定不存在')
        if method == 'sync.head':
            return {'cursor': self.head()}, []
        if method == 'sync.open':
            after = p.get('after')
            head = self.head()
            if type(after) is not int or not 0 <= after <= head:
                raise ProtocolError('GAP', '无法从指定游标续读')
            self.listening = True
            self.acked = after
            self.sent_cursor = head
            return {'head': head}, [*self.events_after(after), self.control('sync.ready', {'through': head})]
        if method == 'sync.ack':
            cursor = p.get('cursor')
            if not self.listening or type(cursor) is not int or not 0 <= cursor <= self.sent_cursor:
                raise ProtocolError('INVALID_CURSOR', 'ACK 必须指向已发出的记录')
            self.acked = max(self.acked, cursor)
            return {'acked': self.acked}, []
        if method == 'mock.typing':
            active = p.get('active')
            if type(active) is not bool:
                raise ProtocolError('INVALID_ARGUMENT', 'active 必须是布尔值')
            return {}, [self.control('typing', {'active': active, 'ttl_ms': 6000})] if self.listening else []
        if method == 'send.lookup':
            key = string(p, 'send_key')
            row = self.db.execute('SELECT remote_id FROM mock_remote WHERE send_key=? AND binding_ref=?',
                                  (key, BINDING)).fetchone()
            return ({'state': 'accepted', 'remote_id': str(row[0])} if row else {'state': 'unknown'}), []
        first = self.head()
        with self.db:
            if method == 'mock.inbound':
                eid = string(p, 'event_id')
                text = string(p, 'text')
                author = p.get('author', 'peer')
                if author not in ('peer', 'self_manual', 'self_unknown'):
                    raise ProtocolError('INVALID_ARGUMENT', '不支持这个模拟发言人')
                self.append('in:' + eid, 'message', {'author': author, 'text': text})
                result = {'recorded': True}
            elif method == 'send.submit':
                key = string(p, 'send_key')
                text = string(p, 'text')
                row = self.db.execute('SELECT * FROM mock_remote WHERE send_key=?', (key,)).fetchone()
                if row and (row['binding_ref'] != BINDING or row['text'] != text):
                    raise ProtocolError('KEY_CONFLICT', '这个发送键已经绑定其他正文或收件人')
                if row is None and p.get('_mock_reject_before'):
                    return {'state': 'failed_before_accept', 'reason_code': 'MOCK_REJECTED'}, []
                if row is None:
                    cur = self.db.execute('INSERT INTO mock_remote(send_key,binding_ref,text) VALUES (?,?,?)',
                                          (key, BINDING, text))
                    rid = str(cur.lastrowid)
                    self.append('ack:' + rid, 'send.receipt', {'send_key': key, 'state': 'accepted', 'remote_id': rid})
                    self.append('echo:' + rid, 'message', {'author': 'self_echo', 'text': text,
                                                          'send_key': key, 'remote_id': rid})
                else:
                    rid = str(row['remote_id'])
                result = {'state': 'unknown'} if p.get('_mock_lose_response') else {'state': 'accepted', 'remote_id': rid}
            else:
                raise ProtocolError('UNSUPPORTED', '不支持这个方法')
        events = self.events_after(first) if self.listening else []
        if events:
            self.sent_cursor = events[-1]['cursor']
        return result, events


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True)
    args = parser.parse_args()
    shim = Shim(args.db)
    for line in sys.stdin.buffer:
        rid = None
        try:
            if len(line) > 262144:
                raise ProtocolError('FRAME_TOO_LARGE', '帧超过样例上限')
            req = json.loads(line)
            if not isinstance(req, dict) or req.get('type') != 'request':
                raise ProtocolError('INVALID_FRAME', '需要 request 帧')
            rid = string(req, 'id')
            method = string(req, 'method')
            params = req.get('params', {})
            if not isinstance(params, dict):
                raise ProtocolError('INVALID_ARGUMENT', 'params 必须是对象')
            result, events = shim.request(method, params)
            response = {'type': 'response', 'id': rid, 'ok': True, 'result': result}
        except (ProtocolError, ValueError, TypeError) as error:
            code = error.code if isinstance(error, ProtocolError) else 'INVALID_FRAME'
            response = {'type': 'response', 'id': rid, 'ok': False,
                        'error': {'code': code, 'message': '请核对输入' if code == 'INVALID_FRAME' else str(error)}}
            events = []
        print(wire(response), flush=True)
        for event in events:
            print(wire(event), flush=True)
    shim.db.close()


if __name__ == '__main__':
    main()
