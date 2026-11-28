#!/usr/bin/env python3
"""원본 아티팩트에서 바뀐 내용을 Firestore(웹앱)에 반영하는 도구.

기준값: Firestore `meta/artifactBase` 에 지난 동기화 때 아티팩트 문서의 칸별 해시(h)와 기준 시각(t0)을 둡니다.
아티팩트(현재) · 기준값 · Firestore(현재)를 칸 단위로 비교해서
  - 아티팩트에서만 바뀐 칸 → 반영
  - 같은 칸을 웹앱에서도 고침 → 충돌로 보고(반영하지 않음)
  - 아티팩트에 새로 생긴 문서 → 추가
  - 아티팩트에서 지워진 문서 → 웹앱에서 안 고쳤으면 삭제 후보(--allow-delete 일 때만 삭제)

사용법 (비밀번호는 VIEW_PIN 환경변수):
  python3 tools/artifact_sync.py --changed changed.jsonl --ids ids.json [--apply] [--allow-delete]
  python3 tools/artifact_sync.py --init-base <폴더>     # 아티팩트 전체(sessions/places/meta.jsonl)로 기준값 만들기

changed.jsonl: 기준 시각(t0) 이후 아티팩트에서 바뀐 문서만, 한 줄에 {"col","id","updatedAt","data"}
ids.json:      아티팩트의 현재 문서 id 전체 {"sessions":[...],"places":[...],"meta":[...]}
"""
import argparse, hashlib, json, os, pathlib, re, sys, urllib.error, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
COLS = ['sessions', 'places', 'meta']
WEB_ONLY = {'meta': {'settings', 'artifactBase'}}   # 웹앱에만 있는 문서
SKIP = {'id', 'updatedAt'}                          # 비교하지 않는 칸


def config():
    t = (ROOT / 'firebase-config.js').read_text(encoding='utf-8')
    g = lambda p: re.search(p, t).group(1)
    pre, post = re.search(r"viewerPassword\s*=\s*pin\s*=>\s*`([^$`]*)\$\{pin\}([^`]*)`", t).groups()
    return g(r"apiKey:\s*'([^']+)'"), g(r"projectId:\s*'([^']+)'"), g(r"VIEWER_EMAIL\s*=\s*'([^']+)'"), pre, post


def call(url, body=None, token=None, method=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method=method or ('POST' if body is not None else 'GET'))
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        return json.loads(urllib.request.urlopen(req, timeout=60).read() or b'{}')
    except urllib.error.HTTPError as e:
        sys.exit(f'요청 실패 {e.code}: {e.read().decode(errors="replace")[:500]}')


# Firestore는 배열 안에 배열을 바로 넣을 수 없어서, 안쪽 배열은 {"_a": [...]} 맵으로 감싸 저장하고 읽을 때 되돌립니다.
def dec(v):
    k, x = next(iter(v.items()))
    if k == 'arrayValue': return [dec(i) for i in x.get('values', [])]
    if k == 'mapValue':
        m = {a: dec(b) for a, b in x.get('fields', {}).items()}
        return m['_a'] if set(m) == {'_a'} and isinstance(m['_a'], list) else m
    if k == 'integerValue': return int(x)
    if k == 'nullValue': return None
    return x


def enc(v, in_list=False):
    if v is None: return {'nullValue': None}
    if isinstance(v, bool): return {'booleanValue': v}
    if isinstance(v, int): return {'integerValue': str(v)}
    if isinstance(v, float): return {'doubleValue': v}
    if isinstance(v, str): return {'stringValue': v}
    if isinstance(v, list):
        arr = {'arrayValue': {'values': [enc(x, True) for x in v]} if v else {}}
        return {'mapValue': {'fields': {'_a': arr}}} if in_list else arr
    if isinstance(v, dict): return {'mapValue': {'fields': {k: enc(x) for k, x in v.items()}}}
    raise TypeError(v)


def h(v):
    """칸 값의 지문. 빈 값(None, '', [])은 모두 같게 봅니다."""
    v = '' if v in (None, '', []) else v
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def hashes(data):
    return {k: h(v) for k, v in data.items() if k not in SKIP}


def read_jsonl(p):
    return [json.loads(l) for l in pathlib.Path(p).read_text(encoding='utf-8').splitlines() if l.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--changed'); ap.add_argument('--ids'); ap.add_argument('--init-base')
    ap.add_argument('--apply', action='store_true'); ap.add_argument('--allow-delete', action='store_true')
    ap.add_argument('--emulator', help='로컬 테스트: firestoreHost:port,authHost:port')
    a = ap.parse_args()
    pin = os.environ.get('VIEW_PIN') or sys.exit('VIEW_PIN 환경변수에 보기 비밀번호를 넣어주세요.')
    key, pid, email, pre, post = config()
    db = f'projects/{pid}/databases/(default)/documents'
    api, auth = 'https://firestore.googleapis.com/v1', 'https://identitytoolkit.googleapis.com'
    if a.emulator:
        fs_host, auth_host = a.emulator.split(',')
        api, auth = f'http://{fs_host}/v1', f'http://{auth_host}/identitytoolkit.googleapis.com'
    tok = call(f'{auth}/v1/accounts:signInWithPassword?key={key}',
               {'email': email, 'password': f'{pre}{pin}{post}', 'returnSecureToken': True})['idToken']
    base_name = f'{db}/meta/artifactBase'

    if a.init_base:
        d = pathlib.Path(a.init_base)
        docs = {c: read_jsonl(d / f'{c}.jsonl') for c in COLS}
        base = {c: {x['id']: hashes(x['data']) for x in docs[c]} for c in COLS}
        t0 = max(x.get('updatedAt') or '' for c in COLS for x in docs[c])
        call(f'{api}/{base_name}', {'fields': {'t0': enc(t0), 'h': enc(base)}}, token=tok, method='PATCH')
        print(f'기준값 저장: t0={t0}, ' + ', '.join(f'{c} {len(base[c])}건' for c in COLS))
        return

    if not (a.changed and a.ids):
        ap.error('--changed 와 --ids 가 필요합니다.')
    got = call(f'{api}/{base_name}', token=tok)
    if 'fields' not in got:
        sys.exit('meta/artifactBase 기준값이 없습니다. 먼저 --init-base 로 만드세요.')
    t0 = dec(got['fields']['t0']); base = dec(got['fields']['h'])
    fs = {c: {x['name'].split('/')[-1]: {k: dec(v) for k, v in x.get('fields', {}).items()}
              for x in call(f'{api}/{db}/{c}?pageSize=300', token=tok).get('documents', [])} for c in COLS}
    changed = read_jsonl(a.changed); ids = json.load(open(a.ids, encoding='utf-8'))
    print(f'기준 시각 t0={t0} / 아티팩트에서 바뀐 문서 {len(changed)}건')

    writes, plan, conflicts, deletes = [], [], [], []
    new_base = {c: dict(base.get(c, {})) for c in COLS}
    for x in changed:
        c, i, art = x['col'], x['id'], {k: v for k, v in x['data'].items() if k not in SKIP}
        b, f = base.get(c, {}).get(i), fs[c].get(i)
        stamp = {'updatedAt': {'timestampValue': x['updatedAt']}} if x.get('updatedAt') else {}
        if b is None and f is None:
            plan.append(f'추가 {c}/{i}: {art.get("title") or art.get("k") or art.get("n") or ""}')
            writes.append({'update': {'name': f'{db}/{c}/{i}', 'fields': {**{k: enc(v) for k, v in art.items()}, **stamp}}, 'currentDocument': {'exists': False}})
            new_base[c][i] = hashes(art); continue
        if f is None:
            conflicts.append(f'{c}/{i}: 웹앱에서 삭제한 문서를 아티팩트에서 고침'); continue
        b = b or {}
        art_changed = [k for k in set(art) | set(b) if h(art.get(k)) != b.get(k, h(None))]
        clash = [k for k in art_changed if h(f.get(k)) != b.get(k, h(None)) and h(f.get(k)) != h(art.get(k))]
        todo = [k for k in art_changed if k not in clash and h(f.get(k)) != h(art.get(k))]
        if clash:
            conflicts.append(f'{c}/{i}: 같은 칸을 양쪽에서 고침 ' + ', '.join(f'{k} (아티팩트 {art.get(k)!r} / 웹앱 {f.get(k)!r})' for k in clash))
        if todo:
            plan.append(f'수정 {c}/{i}: ' + ', '.join(f'{k} {f.get(k)!r} → {art.get(k)!r}' for k in todo))
            fields = {k: enc(art.get(k, '')) for k in todo}
            writes.append({'update': {'name': f'{db}/{c}/{i}', 'fields': {**fields, **stamp}}, 'updateMask': {'fieldPaths': list(fields) + list(stamp)}, 'currentDocument': {'exists': True}})
        new_base[c][i] = {**b, **{k: h(art.get(k)) for k in art_changed if k not in clash}}
    for c in COLS:
        for i in set(base.get(c, {})) - set(ids.get(c, [])):
            if i in WEB_ONLY.get(c, set()):
                continue
            f = fs[c].get(i)
            new_base[c].pop(i, None)
            if f is None:
                continue
            web_edit = [k for k, hv in base[c][i].items() if h(f.get(k)) != hv]
            if web_edit:
                conflicts.append(f'{c}/{i}: 아티팩트에서 지웠지만 웹앱에서 고침 {web_edit}'); new_base[c][i] = base[c][i]; continue
            deletes.append(f'{c}/{i}: {f.get("title") or f.get("k") or f.get("n") or ""}')
            if a.allow_delete:
                writes.append({'delete': f'{db}/{c}/{i}', 'currentDocument': {'exists': True}})
            else:
                new_base[c][i] = base[c][i]

    print('\n'.join(plan) or '반영할 수정·추가 없음')
    if deletes: print(('삭제' if a.allow_delete else '삭제 후보(--allow-delete 로 삭제)') + ':\n  ' + '\n  '.join(deletes))
    if conflicts: print('충돌(반영 안 함, 사람이 결정):\n  ' + '\n  '.join(conflicts))
    if not a.apply:
        print('(미리보기) --apply 를 붙이면 반영합니다.'); return
    new_t0 = max([t0] + [x.get('updatedAt') or '' for x in changed])
    writes.append({'update': {'name': base_name, 'fields': {'t0': enc(new_t0), 'h': enc(new_base)}}})
    call(f'{api}/{db}:commit', {'writes': writes}, token=tok)
    print(f'반영 완료: 쓰기 {len(writes) - 1}건, 새 기준 시각 {new_t0}')


if __name__ == '__main__':
    main()
