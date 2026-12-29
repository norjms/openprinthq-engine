"""Who a chat account acts as when the engine has no sign-in of its own.

Behind OpenPrintHQ's hub the engine runs without sign-in: people and their rights are the hub's, and the engine has no
users a chat account could be linked to. There an owner chooses what a chat account may do, and it is linked to one of
two engine accounts made for this. Neither has a password, so nobody can sign in with one, also not when the engine's
sign-in is turned on later.
"""

from __future__ import annotations

from sqlalchemy import select

from backend.app.core.permissions import Permission as _P
from backend.app.models.group import Group
from backend.app.models.user import User

_LOOK = [_P.PRINTERS_READ, _P.CAMERA_VIEW, _P.QUEUE_READ_ALL, _P.ARCHIVES_READ_ALL]
_CONTROL = [*_LOOK, _P.PRINTERS_CONTROL, _P.PRINTERS_UPDATE, _P.QUEUE_CREATE, _P.LIBRARY_READ_ALL]

# What an owner picks: (account, group, permissions).
ACCESS = {
    "look": ("chat-look", "Chat: look", _LOOK),
    "control": ("chat-control", "Chat: look and control", _CONTROL),
}
ACCESS_USERS = {name for name, _, _ in ACCESS.values()}
ACCESS_OF_USER = {name: access for access, (name, _, _) in ACCESS.items()}


async def access_user(db, access: str) -> User:
    """The account for ``look`` or ``control``, made when it isn't there yet. The caller commits."""
    name, group_name, permissions = ACCESS[access]
    group = (await db.execute(select(Group).where(Group.name == group_name))).scalar_one_or_none()
    if group is None:
        group = Group(name=group_name, description="What a linked chat account may do. Made by the chat agent.")
        db.add(group)
    group.permissions = [p.value for p in permissions]
    user = (await db.execute(select(User).where(User.username == name))).scalar_one_or_none()
    if user is None:
        user = User(username=name, password_hash=None, role="user", groups=[group])
        db.add(user)
    elif group not in user.groups:
        user.groups.append(group)
    await db.flush()
    return user
