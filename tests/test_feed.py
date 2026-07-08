"""
tests/test_feed.py — Mixtape

Regression tests for the "Friends Listening Now" feed (Issue #2).

Before the fix, get_friends_listening_now used a rolling 24-hour window,
so a friend's late-night listen kept appearing as "listening now" the next
morning. These tests pin the behavior to the current calendar day.
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def two_friends(app):
    """A user with one friend and one shared song to listen to."""
    with app.app_context():
        me = User(username="me", email="me@example.com")
        friend = User(username="friend", email="friend@example.com")
        db.session.add_all([me, friend])
        db.session.flush()

        db.session.execute(friendships.insert().values(user_id=me.id, friend_id=friend.id))
        db.session.execute(friendships.insert().values(user_id=friend.id, friend_id=me.id))

        song = Song(title="Neon City", artist="Test Artist", shared_by=me.id)
        db.session.add(song)
        db.session.commit()
        yield {"me": me, "friend": friend, "song": song}


def _today_start():
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def test_friend_who_listened_today_appears(app, two_friends):
    """A friend who listened earlier today shows up in the feed."""
    with app.app_context():
        me, friend, song = two_friends["me"], two_friends["friend"], two_friends["song"]
        db.session.add(ListeningEvent(
            user_id=friend.id, song_id=song.id,
            listened_at=_today_start() + timedelta(hours=2),
        ))
        db.session.commit()

        names = [f["friend"]["username"] for f in get_friends_listening_now(me.id)]
        assert "friend" in names


def test_friend_who_listened_yesterday_evening_is_excluded(app, two_friends):
    """
    A friend whose only listen was late yesterday evening must NOT appear the
    next morning, even though it is less than 24 hours ago. This is the exact
    scenario from Issue #2 (darius listened at 11pm, still showed at 9am).
    """
    with app.app_context():
        me, friend, song = two_friends["me"], two_friends["friend"], two_friends["song"]
        yesterday_evening = _today_start() - timedelta(hours=1)  # 11pm yesterday
        db.session.add(ListeningEvent(
            user_id=friend.id, song_id=song.id, listened_at=yesterday_evening,
        ))
        db.session.commit()

        names = [f["friend"]["username"] for f in get_friends_listening_now(me.id)]
        assert "friend" not in names
