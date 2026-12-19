"""按推送目标保存最近 NGA 文字清单，不改变当前用户的交互焦点。"""
import re


EXPAND = re.compile(r'/?展开[ \t]*([0-9]{1,5})')
KIND = 'forum_nga'


class ForumBridge:
    def __init__(self, bot):
        self.bot = bot

    def bind(self, key, instance):
        if key == 'forum':
            instance.on_nga_list = self._remember

    def _enabled(self):
        return (self.bot.settings.get('linkage') or {}).get('forum_expand', False)

    def matches(self, text):
        return bool(self._enabled() and EXPAND.fullmatch(text.strip()))

    def _remember(self, umo, links):
        forum = self.bot.active.get('forum')
        nga = self.bot.active.get('nga')
        if not self._enabled() or not forum or not nga:
            return
        if links and umo not in forum.state.bound_umos:
            return
        # 空元组使解绑前的编号失效。只缓存编号映射，不保存标题、原链或 Cookie。
        tids = tuple(nga.topic_id(link) for link in links)
        self.bot.contexts.put((umo, ''), KIND, tids, ttl=1800)

    async def handle(self, event, text):
        match = EXPAND.fullmatch(text.strip())
        if not self._enabled() or not match:
            return
        event.stop_event()
        umo = event.unified_msg_origin
        forum = self.bot.active.get('forum')
        nga = self.bot.active.get('nga')
        if not forum or not nga:
            yield event.plain_result('请先启用论坛推送和 NGA 帖子预览。')
            return
        if umo not in forum.state.bound_umos:
            yield event.plain_result('本会话未绑定论坛推送。')
            return
        if not event.is_private_chat() and not event.is_admin():
            yield event.plain_result('群聊仅管理员可按编号展开帖子。')
            return
        tids = self.bot.contexts.get((umo, ''), KIND)
        index = int(match[1])
        if not tids:
            yield event.plain_result('本会话近 30 分钟内没有可用的 NGA 文字清单。')
        elif not 1 <= index <= len(tids):
            yield event.plain_result(f'请按最近 NGA 清单的编号展开（1–{len(tids)}）。')
        elif not tids[index - 1]:
            yield event.plain_result('该条目没有有效的 NGA 原帖链接。')
        else:
            await nga.preview_tid(event, tids[index - 1])
