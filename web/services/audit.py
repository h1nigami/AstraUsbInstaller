from web.repositories import audit as repo
from web.services import auth


def record(conn, login, ip, action, target="", details=""):
    repo.add(conn, login, ip, action, target, details)


def find(conn, actor, login=None, since=None, until=None):
    auth.require(actor, "journal")
    return repo.find(conn, login=login or None, since=since or None, until=until or None)
