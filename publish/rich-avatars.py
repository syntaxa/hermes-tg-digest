#!/usr/bin/env python3
"""Add existing custom-emoji avatars to an existing Rich HTML digest. Dry-run by default."""
import argparse
import asyncio
import json
from html import escape
from pathlib import Path

from telethon import TelegramClient, functions, types, utils
from telethon.sessions import MemorySession


def heading_html(text, avatars, *, preserve_position=False):
    emoji = None
    was_prefix = False
    if isinstance(text, types.TextConcat):
        first, space, last = text.texts
        was_prefix = isinstance(first, types.TextCustomEmoji)
        emoji, link = (first, last) if was_prefix else (last, first)
        if not isinstance(space, types.TextPlain) or space.text != ' ' or not isinstance(emoji, types.TextCustomEmoji):
            raise ValueError('unsupported channel heading')
    else:
        link = text
    if not isinstance(link, types.TextUrl):
        raise ValueError('unsupported channel link')
    html = link_html(link)
    custom = avatars.get(link.url, (emoji.document_id, emoji.alt) if emoji else None)
    if custom:
        document_id, alt = custom
        if type(document_id) is not int or document_id <= 0 or not isinstance(alt, str) or not alt:
            raise ValueError(f'invalid avatar for {link.url}')
        icon = f'<tg-emoji emoji-id="{document_id}">{escape(alt)}</tg-emoji>'
        html = f'{icon} {html}' if not preserve_position or was_prefix else f'{html} {icon}'
    return html, link.url, custom[0] if custom else None


def link_html(text):
    if not isinstance(text, types.TextUrl) or not isinstance(text.text, types.TextPlain):
        raise ValueError('unsupported link')
    return f'<a href="{escape(text.url, quote=True)}">{escape(text.text.text)}</a>'


def render(rich, avatars, *, preserve_position=False):
    if not rich or rich.part:
        raise ValueError('expected a complete Rich Message')
    blocks, files, state = [], [], {}
    photos = {photo.id: photo for photo in rich.photos}
    for block in rich.blocks:
        if isinstance(block, (types.PageBlockHeading1, types.PageBlockParagraph)) and isinstance(block.text, types.TextPlain):
            tag = 'h1' if isinstance(block, types.PageBlockHeading1) else 'p'
            blocks.append(f'<{tag}>{escape(block.text.text)}</{tag}>')
        elif isinstance(block, types.PageBlockHeading2):
            html, url, avatar = heading_html(block.text, avatars, preserve_position=preserve_position)
            if url in state:
                raise ValueError(f'duplicate channel heading: {url}')
            state[url] = avatar
            blocks.append(f'<h2>{html}</h2>')
        elif isinstance(block, types.PageBlockHeading3):
            blocks.append(f'<h3>{link_html(block.text)}</h3>')
        elif isinstance(block, types.PageBlockDivider):
            blocks.append('<hr>')
        elif isinstance(block, types.PageBlockPhoto) and not (block.url or block.webpage_id or block.spoiler) and all(isinstance(item, types.TextEmpty) for item in (block.caption.text, block.caption.credit)):
            name = f'p{len(files) + 1}'
            files.append(types.InputRichFilePhoto(name, utils.get_input_photo(photos[block.photo_id])))
            blocks.append(f'<img src="tg://photo?id={name}">')
        else:
            raise ValueError(f'unsupported block: {type(block).__name__}')
    if avatars.keys() - state.keys():
        raise ValueError('avatar map contains a URL absent from the message')
    return '\n'.join(blocks), files, state


async def run(args):
    cfg = json.loads(args.config.read_text())
    avatars = json.loads(args.avatars.read_text())
    if not isinstance(avatars, dict) or not avatars or args.message_id <= 0:
        raise ValueError('expected a positive message ID and a non-empty avatar map')
    # Use the configured user session without opening its SQLite DB for writing.
    import sqlite3
    from telethon.crypto import AuthKey
    session_path = Path(cfg['user_session_dir']).expanduser().resolve() / 'user.session'
    session = MemorySession()
    with sqlite3.connect(session_path.as_uri() + '?mode=ro', uri=True) as db:
        dc, address, port, key = db.execute('select dc_id, server_address, port, auth_key from sessions').fetchone()
    session.set_dc(dc, address, port)
    session.auth_key = AuthKey(key)
    async with TelegramClient(session, cfg['api_id'], cfg['api_hash'], receive_updates=False) as client:
        me = await client.get_me()
        channel = await client.get_entity(args.channel)
        if me is None or not me.premium or not isinstance(channel, types.Channel) or channel.id != abs(int(cfg['target_channel_id'])) % 10**12:
            raise ValueError('expected a Premium user and the configured destination channel')
        if not (channel.creator or (channel.admin_rights and channel.admin_rights.edit_messages)):
            raise ValueError('missing channel edit rights')
        peer = await client.get_input_entity(channel)

        async def read():
            msg = await client.get_messages(peer, ids=args.message_id)
            if msg and msg.rich_message and msg.rich_message.part:
                result = await client(functions.messages.GetRichMessageRequest(peer, args.message_id))
                msg = next(item for item in result.messages if item.id == args.message_id)
            if not msg or not msg.rich_message:
                raise ValueError('not a Rich Message')
            return msg.rich_message

        original = await read()
        expected, files, state = render(original, avatars)
        old, _, _ = render(original, {}, preserve_position=True)
        print(f'{args.channel} / {args.message_id}: {len(avatars)} requested avatars, {len(files)} illustrations')
        if not args.apply or old == expected:
            print('Preview only' if not args.apply else 'Already up to date')
            return
        rich = types.InputRichMessageHTML(expected, rtl=original.rtl, noautolink=True, files=files or None)
        await client(functions.messages.EditMessageRequest(peer, args.message_id, rich_message=rich))
        verified, images, actual = render(await read(), {}, preserve_position=True)
        if verified != expected or actual != state or [f.photo.id for f in images] != [f.photo.id for f in files]:
            raise RuntimeError('Telegram accepted the edit, but readback differs; inspect before retrying')
        print(f'Verified edited message {args.message_id}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--channel', required=True, help='Destination username; checked against config')
    parser.add_argument('--message-id', type=int, required=True)
    parser.add_argument('--avatars', type=Path, required=True, help='JSON map of channel URL to [emoji ID, fallback emoji]')
    parser.add_argument('--apply', action='store_true', help='Edit the message; default is read-only')
    asyncio.run(run(parser.parse_args()))
