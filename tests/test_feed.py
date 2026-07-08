"""
tests/test_feed.py — Mixtape

Regression tests for the "Friends Listening Now" feed (Issue #2).

Before the fix, get_friends_listening_now used a rolling 24-hour window, so a
friend whose last listen was yesterday evening kept showing up as "listening
now" until the same time the next day. The feed should instead only include
listens from the current calendar day (UTC).
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def social_graph(app):
    """A user with two friends and one shared song to listen to."""
    with app.app_context():
        me = User(username="me", email="me@example.com")
        today_friend = User(username="today_friend", email="today@example.com")
        yesterday_friend = User(username="yesterday_friend", email="yest@example.com")
        db.session.add_all([me, today_friend, yesterday_friend])
        db.session.flush()

        for friend in (today_friend, yesterday_friend):
            db.session.execute(friendships.insert().values(user_id=me.id, friend_id=friend.id))
            db.session.execute(friendships.insert().values(user_id=friend.id, friend_id=me.id))

        song = Song(title="Neon City", artist="Static Era", shared_by=me.id)
        db.session.add(song)
        db.session.commit()
        yield {"me": me, "today_friend": today_friend,
               "yesterday_friend": yesterday_friend, "song": song}


def test_listening_now_excludes_yesterday_but_includes_today(app, social_graph):
    """
    A friend who listened yesterday evening must NOT appear; a friend who
    listened today MUST appear. This tests both sides of the midnight boundary.
    """
    from services.feed_service import get_friends_listening_now

    with app.app_context():
        me = social_graph["me"]
        song = social_graph["song"]
        today_friend = social_graph["today_friend"]
        yesterday_friend = social_graph["yesterday_friend"]

        now = datetime.now(timezone.utc)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # Just before today's midnight -> counts as yesterday -> excluded.
        db.session.add(ListeningEvent(
            user_id=yesterday_friend.id, song_id=song.id,
            listened_at=midnight - timedelta(seconds=1),
        ))
        # A listen from today -> included. Use now to stay <= the internal cutoff.
        db.session.add(ListeningEvent(
            user_id=today_friend.id, song_id=song.id, listened_at=now,
        ))
        db.session.commit()

        feed = get_friends_listening_now(me.id)
        usernames = {entry["friend"]["username"] for entry in feed}

        assert "today_friend" in usernames
        assert "yesterday_friend" not in usernames


def test_listening_now_empty_when_no_recent_listens(app, social_graph):
    """A friend whose only listen was days ago should not appear."""
    from services.feed_service import get_friends_listening_now

    with app.app_context():
        me = social_graph["me"]
        song = social_graph["song"]
        yesterday_friend = social_graph["yesterday_friend"]

        db.session.add(ListeningEvent(
            user_id=yesterday_friend.id, song_id=song.id,
            listened_at=datetime.now(timezone.utc) - timedelta(days=3),
        ))
        db.session.commit()

        feed = get_friends_listening_now(me.id)
        assert feed == []
