#!/usr/bin/env python3
"""Sync avatar versions and enrich already published Rich Messages. Never publishes a post."""
import argparse
import asyncio
import fcntl
import json
from pathlib import Path
import runpy
import sqlite3
import sys
from contextlib import closing

from telethon import TelegramClient, functions, types, utils
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

from avatar_registry import AvatarRegistry, sync_sources

render = runpy.run_path(str(Path(__file__).with_name('rich-avatars.py')))['render']


def user_client(cfg, base):
    path = (Path(cfg.get('user_session_dir', str(base / 'session'))).expanduser().resolve() / 'user.session')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        dc, address, port, key = db.execute('select dc_id,server_address,port,auth_key from sessions').fetchone()
        entities = db.execute('select id,hash,username,phone,name from entities').fetchall()
    session = MemorySession()
    session.set_dc(dc, address, port)
    session.auth_key = AuthKey(key)
    session._entities.update(entities)
    return TelegramClient(session, cfg['api_id'], cfg['api_hash'], receive_updates=False,
                          request_retries=0, flood_sleep_threshold=0)


async def enrich(client, peer, job, registry):
    async def read():
        msg = await client.get_messages(peer, ids=job['message_id'])
        if msg and msg.rich_message and msg.rich_message.part:
            reply = await client(functions.messages.GetRichMessageRequest(peer, msg.id))
            msg = next(item for item in reply.messages if item.id == msg.id)
        if not msg or not msg.rich_message:
            raise ValueError('published Rich Message unavailable')
        return msg.rich_message

    original = await read()
    old, _, headings = render(original, {}, preserve_position=True)
    if list(headings) != [row['channel_url'] for row in job['sources']]:
        raise ValueError('queued channel headings differ from the published message')
    avatars = {row['channel_url']: emoji for row in job['sources']
               if (emoji := registry.ready(row['channel_id'], row['photo_id'])) is not None}
    new, files, expected = render(original, avatars)
    if new == old:
        return 'unchanged'
    rich = types.InputRichMessageHTML(new, rtl=original.rtl, noautolink=True, files=files or None)
    await client(functions.messages.EditMessageRequest(peer, job['message_id'], rich_message=rich))
    actual, media, ids = render(await read(), {}, preserve_position=True)
    if actual != new or ids != expected or [f.photo.id for f in media] != [f.photo.id for f in files]:
        raise RuntimeError('Telegram readback does not match the edited release')
    return 'edited'


async def worker(cfg, base, mode):
    folder = base / 'rich-outbox'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        jobs = sorted(folder.glob('edit-*.json'))
        if mode == 'dry-run':
            for path in jobs:
                job = json.loads(path.read_text())
                print(f"Pending edit {job['target_id']}/{job['message_id']}: {len(job['sources'])} channels")
            print(f'Pending edits: {len(jobs)}')
            return 0
        if mode == 'enrich' and not jobs:
            return 0
        registry = AvatarRegistry(base / 'avatar-registry.sqlite3')
        async with user_client(cfg, base) as client:
            me = await client.get_me()
            if not me or not me.premium:
                raise RuntimeError('avatar worker requires an authorized Premium user')
            configured = cfg['target_channel_id']
            target_ref = types.PeerChannel(utils.resolve_id(int(configured))[0]) if str(configured).lstrip('-').isdigit() else configured
            target = await client.get_entity(target_ref)
            if not isinstance(target, types.Channel) or not (target.creator or (target.admin_rights and target.admin_rights.edit_messages)):
                raise RuntimeError('avatar worker requires edit rights in the configured channel')
            peer = await client.get_input_entity(target)
            failed = 0
            if mode != 'enrich':
                snapshot = base / 'rich-sources.json'
                sources = json.loads(snapshot.read_text()) if snapshot.exists() else []
                failures = await sync_sources(client, registry, sources)
                for cid, reason in failures:
                    print(f'Avatar sync {cid}: {reason}', file=sys.stderr)
                failed += len(failures)
                if mode == 'sync':
                    return int(bool(failed))
            for path in jobs:
                try:
                    job = json.loads(path.read_text())
                    if job['target_id'] != target.id or path.name != f"edit-{target.id}-{job['message_id']}.json":
                        raise ValueError('job target or message ID does not match the outbox')
                    outcome = await enrich(client, peer, job, registry)
                    path.rename(path.with_suffix('.done'))
                    print(f"Avatar edit {job['message_id']}: {outcome}")
                except Exception as exc:
                    print(f'{path.name}: {type(exc).__name__}: {exc}', file=sys.stderr)
                    failed += 1
            return int(bool(failed))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--config', required=True, type=Path)
    ap.add_argument('--mode', choices=('dry-run', 'sync', 'enrich', 'all'), default='dry-run')
    args = ap.parse_args()
    cfg = json.loads(args.config.read_text())
    if cfg.get('rich_messages') is not True:
        ap.error('rich_messages must be enabled')
    base = Path(cfg.get('digest_dir', str(args.config.parent))).expanduser()
    return asyncio.run(worker(cfg, base, args.mode))


if __name__ == '__main__':
    sys.exit(main())
