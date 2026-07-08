# Project 5 — Mixtape Bug Hunt: Submission

**Branch:** `bugfix/mixtape`
Bugs fixed: **all 5** (Issues #1–#5), each as its own commit. Regression tests added for the two bugs that had no prior coverage (#2 and #4).

---

## AI Usage

I did the investigation, reproduction, and fixes myself, and used an AI assistant (Claude Code) as a targeted helper for the parts where it saved time without doing the thinking for me. Being specific:

- **Faster orientation.** After reading the routes and models myself, I had the AI produce a one-line summary of each `services/` file and spell out the route → service call chains so I didn't have to hand-write them (e.g. `POST /songs/<id>/rate` → `routes/songs.py:rate` → `notification_service.rate_song`). I cross-checked these against the actual code — they were accurate, so I used them to speed up the codebase map rather than transcribing everything by hand.

- **Quick reference lookups.** Rather than break flow to look things up, I asked the AI to confirm what `datetime.weekday()` returns for Sunday (6, with Monday = 0). I then verified that against the shipped `test_streak_increments_on_sunday` test, which already pinned Sunday to `weekday() == 6` and was failing — so the fix was confirmed by the test, not by taking the AI's word.

- **Test boilerplate.** For the two bugs with no existing coverage (#2 feed, #4 notifications), I had the AI scaffold the pytest fixture/setup boilerplate to match the style of the existing test files, then I wrote/checked the actual assertions and boundary cases myself (the midnight cutoff test in particular).

- **Where I overrode the AI.** On Issue #3, the AI's explanation stopped at "the `outerjoin` fans out one row per tag, so a 3-tag song appears 3×." That's true at the SQL level, but when I actually ran `search_songs("Anthem")` it returned the song **once**. I dug in myself: a raw column query returned 3 rows while the full-entity query returned 1, because SQLAlchemy 2.0's legacy `Query` auto-uniquifies entities by primary key. The AI's account was incomplete — running the code is what surfaced that the defect is real but *latent* here, and that's why I still removed the join at the source rather than assuming it was a non-issue.

- **Verified myself throughout.** Every bug was reproduced before I changed any code (failing pytest for #1/#5; a Flask shell / script for #2/#4; a raw-vs-entity row-count comparison for #3), and every fix was re-run through the same reproduction plus the full suite (17 passing) afterward.

---

## Codebase Map

Mixtape is a Flask + SQLAlchemy REST API. It follows a strict **route → service → model** layering: routes parse input and format JSON responses; all business logic lives in `services/`; `models.py` defines the data.

### Main files and their roles

- **`app.py`** — Flask application factory (`create_app`). Creates the `SQLAlchemy` object `db`, configures the SQLite database (`mixtape.db`), registers the four blueprints under URL prefixes (`/songs`, `/playlists`, `/users`, `/feed`), and runs `db.create_all()`. Note: `db` is defined here and imported by `models.py`, which is why running `python app.py` double-imports — use `flask run` with `FLASK_APP=app:create_app`.

- **`models.py`** — Defines the schema. Regular models: **User, Tag, Song, ListeningEvent, Rating, Playlist, Notification**. Three association tables: `friendships` (symmetric self-referential M2M on User), `song_tags` (Song ↔ Tag M2M), and `playlist_entries` (Playlist ↔ Song M2M **with extra columns** `position`, `added_by`, `added_at`). Key detail: a playlist's song order is an explicit `position` integer on the join table, not insertion order. Ratings are their own model (not a column on Song) with a `UniqueConstraint(user_id, song_id)` so one user has at most one rating per song.

- **`routes/`** — One blueprint per resource. Each handler does input validation and delegates immediately to a service, then wraps the return value in `jsonify`. `ValueError` from a service becomes a 400/404. No business logic here.
  - `songs.py`: `/search`, `/<id>`, `/<id>/rate` (POST), `/<id>/listen` (POST)
  - `playlists.py`: create, `/<id>`, `/<id>/songs` (GET + POST)
  - `users.py`: profile, `/<id>/streak`, `/<id>/notifications`, mark-read
  - `feed.py`: `/<id>/listening-now`, `/<id>/activity`

- **`services/`** — Where all logic (and all five bugs) live: `streak_service`, `feed_service`, `search_service`, `notification_service`, `playlist_service`.

- **`seed_data.py`** — Drops & recreates all tables and inserts 5 users with a fixed friend graph, 13 songs (deliberately with 0-tag, 1-tag, and 3-tag songs to exercise the search fan-out), 3 playlists, recent + older listening events, streak values, and one example playlist-add notification.

- **`tests/`** — `test_streaks.py`, `test_search.py`, `test_playlists.py`. Notably, these already contain **failing** tests that encode the correct behavior for Issues #1, #3, and #5 (e.g. `test_streak_increments_on_sunday`, `test_playlist_returns_all_songs`). I added `test_feed.py` and `test_notifications.py` for #2 and #4.

### Data flow — rating a song and (after my fix) notifying the sharer

1. Client sends `POST /songs/<song_id>/rate` with JSON `{user_id, score}`.
2. `routes/songs.py:rate` validates `user_id` and `score` are present, then calls `notification_service.rate_song(user_id, song_id, int(score))`.
3. `rate_song` validates the score range (1–5), loads the `Song` and rater `User`, then upserts a `Rating` (updates the existing row if the user already rated this song, thanks to the unique constraint; otherwise inserts).
4. `db.session.commit()` persists the rating.
5. **(The fix for Issue #4)** If the rater is not the song's original sharer, it calls `create_notification(user_id=song.shared_by, notification_type="song_rated", body=...)`, which inserts a `Notification` row for the sharer.
6. The route returns `rating.to_dict()` with HTTP 201. The sharer later sees the notification via `GET /users/<id>/notifications` → `notification_service.get_notifications`.

This mirrors the already-working flow for `add_to_playlist`, which notifies the sharer when their song is added to a playlist.

### Patterns I noticed

- **Uniform route→service delegation.** Every route is a thin adapter; services never touch `request`/`jsonify`. This made tracing each bug to a single service function fast.
- **Services validate and raise `ValueError`;** routes translate that into HTTP status codes. So "not found" logic is centralized in services.
- **Timestamps are UTC-aware** (`datetime.now(timezone.utc)`) at write time, but `last_listened_at` read back from SQLite can be naive — `streak_service` defensively re-attaches `timezone.utc`. Time-boundary logic is a recurring theme (Issues #1 and #2 are both boundary bugs).
- **Association tables carry meaning.** `playlist_entries.position` drives ordering; `song_tags` cardinality is what makes the search join fan out.

---

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting

1. **Issue:** #1 — listening streak resets to 1 when the consecutive day lands on a Sunday.
2. **How I reproduced it:** The repo already ships a failing test, `tests/test_streaks.py::test_streak_increments_on_sunday`, which calls `update_listening_streak` for a Saturday then a Sunday and asserts the streak becomes 2. Running `pytest` showed it failing with `assert 1 == 2` — the streak reset instead of incrementing. That matches kenji's report exactly ("both times it was a Sunday").
3. **How I found the root cause:** Route path `GET /users/<id>/streak` → `get_streak` just reads the stored value, so the write path is the culprit: `POST /songs/<id>/listen` → `record_listening_event` → `update_listening_streak`. Reading `update_listening_streak`, the increment branch stood out: `elif days_since_last == 1 and today.weekday() != 6:`. The `and today.weekday() != 6` clause is the only weekday-dependent logic in the function — the moment I saw a weekday check inside "did I listen yesterday?" logic, I knew that was it.
4. **The root cause:** Python's `datetime.weekday()` returns **6 for Sunday** (Monday = 0). The increment branch required `days_since_last == 1 AND today.weekday() != 6`. So whenever the current day is a Sunday, the increment condition is false even though the user listened yesterday (Saturday) — execution falls through to the `else`, which sets `listening_streak = 1`. A weekday has no business gating a consecutive-day streak at all; streaks depend only on whether the gap between listens is exactly one calendar day.
5. **My fix and side-effect check:** I removed the `and today.weekday() != 6` clause so the branch is simply `elif days_since_last == 1:`. Side-effects checked: the same-day (`days_since_last == 0`, no change), new-user (streak = 1), and skipped-day (`> 1` day → reset) branches are untouched. All existing streak tests still pass, including `test_streak_does_not_double_count_same_day` and `test_streak_resets_after_skipped_day`, confirming I only fixed the Sunday case without weakening the reset behavior.

### Issue #2 — Friends Listening Now shows people from yesterday

1. **Issue:** #2 — the "Friends Listening Now" feed shows friends whose last listen was yesterday evening.
2. **How I reproduced it:** In a Flask shell I deleted darius's seeded events and gave him a single `ListeningEvent` 20 hours in the past (i.e. yesterday evening from a morning "now"), then called `get_friends_listening_now(nova.id)`. darius appeared in the feed. Exactly nova's report: someone who last listened last night still shows as "listening now" the next morning.
3. **How I found the root cause:** `GET /feed/<id>/listening-now` → `feed_service.get_friends_listening_now`. The recency filter is `ListeningEvent.listened_at >= cutoff`, and `cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD` with `RECENT_THRESHOLD = timedelta(hours=24)`. Seeing "24 hours *before now*" rather than "start of today" made the behavior obvious.
4. **The root cause:** The cutoff was a **rolling 24-hour window**, not a calendar-day boundary. At 9:00am the cutoff is 9:00am *yesterday*, so an 11:00pm-yesterday listen (10 hours old) is still `>= cutoff` and is included. The window slides forward with the clock, which is precisely why yesterday's activity "hangs around until the same time the next day." The feature is meant to show *today's* listeners.
5. **My fix and side-effect check:** I replaced the rolling threshold with the start of the current UTC day: `cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)`, and removed the now-unused `RECENT_THRESHOLD` constant and `timedelta` import. Boundary check (both sides, as the brief asks): I added `tests/test_feed.py`, which places one friend's listen at `midnight - 1 second` (yesterday → excluded) and another's at `now` (today → included) and asserts only today's friend appears. I left `get_activity_feed` alone — it is intentionally not recency-filtered (its docstring says so), so this change doesn't affect it.

### Issue #3 — The same song keeps showing up twice in search

1. **Issue:** #3 — multi-tag songs can appear two or three times in search results.
2. **How I reproduced it (and an important caveat):** I ran `search_songs("Anthem")` against the seeded DB and got **one** result, not three — so the *reported symptom does not reproduce in this environment*. Digging in, I ran the underlying join two ways: `db.session.query(Song.id).outerjoin(song_tags, ...)` returned **3 rows** for the 3-tag song "Crown Heights Anthem", while `db.session.query(Song).outerjoin(song_tags, ...)` (full entity, what `search_songs` uses) returned **1**. So the row fan-out is genuinely present; it is masked at the entity level.
3. **How I found the root cause:** `GET /songs/search` → `search_service.search_songs`. The query does `.outerjoin(song_tags, Song.id == song_tags.c.song_id)` even though the `WHERE` clause only filters on `Song.title`/`Song.artist` — the join contributes nothing to filtering. A relational join against a one-to-many (`song_tags`) produces one row per matching tag, so a 3-tag song yields 3 rows. The reason it collapses to 1 here: SQLAlchemy 2.0's legacy `Query` API automatically de-duplicates full-entity results by primary key. Confirmed by the raw-column count (3) vs. full-entity count (1) and `sqlalchemy.__version__ == 2.0.51`.
4. **The root cause:** An unnecessary `outerjoin(song_tags)` fans out one result row per tag. The duplicates users reported are the direct consequence; whether they surface depends entirely on whether the ORM/driver uniquifies entities (it does for legacy `Query.all()` on a single entity, but not for column selects or `select().all()` without `.unique()`). The join is a latent defect regardless — it should not be there.
5. **My fix and side-effect check:** I removed the `outerjoin(song_tags, ...)` entirely (and the now-unused `Tag`/`song_tags` imports). Tags are still returned because `Song.to_dict()` loads them via the `Song.tags` relationship (`lazy="subquery"`) — I verified the search result still contains the correct `tags` list. This eliminates the fan-out at the source, so the code is correct even in environments where the ORM would *not* have de-duplicated. All three `test_search.py` duplicate tests (`no_duplicates_single_tag`, `_multi_tag`, `_no_tag`) pass, and the empty-result and basic-match tests still pass.

### Issue #4 — Notified on playlist-add but not on rating

1. **Issue:** #4 — rating a shared song never produces a notification for the sharer.
2. **How I reproduced it:** In a Flask shell I recorded the sharer's notification count, called `rate_song(kenji.id, song.id, 5)` for a song shared by simone, and re-counted. Count stayed at 0 — the rating persisted (visible on the song) but no notification was created. This matches aaliya's report ("rating is saved… but no notification is ever created").
3. **How I found the root cause:** Following the brief's hint, I compared the two notification paths in `notification_service.py` line-by-line. `add_to_playlist` ends with an explicit `if song.shared_by != added_by_user_id: create_notification(...)` block. `rate_song` ends at `db.session.commit(); return rating` — there is no `create_notification` call anywhere in it. The bug is structural (a missing step), not a typo.
4. **The root cause:** `rate_song` was never wired to the notification system. It validates, upserts the `Rating`, commits, and returns — full stop. The working playlist flow proves the intended pattern (notify `song.shared_by` when someone else interacts with their song); ratings simply never had that step implemented.
5. **My fix and side-effect check:** After the commit in `rate_song`, I added the same guarded notification the playlist path uses: `if song.shared_by != user_id: create_notification(user_id=song.shared_by, notification_type="song_rated", body=f"{rater.username} rated your song '{song.title}' {score} stars.")`. I placed it after the commit so the rating is persisted even if notification creation were to fail. Side-effects: the `song`/`rater` objects were already loaded and validated earlier in the function, so no extra queries or new failure modes on the happy path; `add_to_playlist` is untouched. I added `tests/test_notifications.py` covering both that rating someone else's song creates exactly one `song_rated` notification and that rating your *own* song creates none (the `!=` guard), so the fix can't spam self-notifications.

### Issue #5 — The last song in a playlist never shows up

1. **Issue:** #5 — the most recently added song in a playlist is always missing.
2. **How I reproduced it:** The repo ships failing tests `test_playlists.py::test_playlist_returns_all_songs` (seeds 5 songs, asserts 5 returned) and `test_playlist_returns_songs_in_order`. `pytest` showed both failing — 4 songs returned instead of 5, and the ordered list missing "Track 5". That is darius's report: 7-song playlist shows 6, the missing one is always the newest.
3. **How I found the root cause:** `GET /playlists/<id>/songs` → `playlist_service.get_playlist_songs`. The query correctly joins `playlist_entries` and orders by `position` ascending. The very last line is `return [song.to_dict() for song in songs[:-1]]`. The `[:-1]` slice was the smoking gun.
4. **The root cause:** `songs[:-1]` drops the final element of the ordered list. Because songs are ordered ascending by `position`, the final element is the highest position — i.e. the most recently added song. So exactly one song, always the newest, is omitted. Adding another song makes the previously-last song no longer last (so it reappears) and pushes the new one into the dropped slot — precisely the "adding a song frees the previous one" behavior in the report.
5. **My fix and side-effect check:** I changed the slice to `for song in songs` (return the full list). Side-effects: the ordering (`order_by(asc(position))`) is unchanged, so `test_playlist_returns_songs_in_order` now passes with all five titles in order; `test_empty_playlist_returns_empty_list` still passes (an empty list sliced or not is still empty, and `[:-1]` on it was already `[]`, so the empty case was never the bug). No other code depends on the truncation.

---

## Test Summary

`pytest tests/` — **17 passed**. This includes the three previously-failing tests that pinned Issues #1, #3, #5, plus the two new regression suites I wrote for #2 (`test_feed.py`) and #4 (`test_notifications.py`).
