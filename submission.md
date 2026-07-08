# Project 5 — Mixtape Bug Hunt — Submission

Branch: `bugfix/mixtape`
Bugs fixed: **all 5** (Issues #1–#5)
Stretch: 4th and 5th bug fixed + regression tests added for the two bugs the starter didn't cover.

---

## AI Usage

I used an AI assistant (Claude) as a navigation and reasoning partner, not as a bug oracle. Concretely:

- **Codebase orientation.** I had the AI summarize each `services/*.py` file's responsibility and trace two call chains (rate → notification, view playlist → songs) so I could sanity-check the mental model I was building from reading `models.py` and the routes myself. This is reflected in the codebase map below.
- **Explaining code I'd already found.** Once I'd narrowed Issue #1 to the date comparison, I asked the AI to confirm what Python's `datetime.weekday()` returns for each day (Monday=0 … Sunday=6) versus `isoweekday()` (Monday=1 … Sunday=7). That confirmed `weekday() == 6` is Sunday and explained why the streak reset only on Sundays.
- **Comparing two code paths.** For Issue #4 I asked it to diff `add_to_playlist()` against `rate_song()` structurally. It correctly pointed out `rate_song()` never calls `create_notification()` — an architectural omission, not a typo, matching the brief's hint.

**Where I had to verify / override the AI:**

- **Issue #3 was the big one.** The AI (and the seed comments, and the starter test comments) all confidently claimed the redundant `song_tags` join causes a song to be returned 3×. When I actually ran `search_songs("Anthem")`, it returned **1** result, and `tests/test_search.py` **passed** unmodified. The AI's explanation was correct about the *SQL fan-out* but wrong about the *observable result*: SQLAlchemy's legacy `Query.all()` uniquifies single-entity rows through the identity map, so the duplicate rows collapse back to one entity. I verified this by counting raw joined rows directly (3 rows) versus the ORM result (1 object). So the "duplicate in search" bug is real at the SQL level and masked by the current query style — I only trusted this after reproducing it both ways myself. See the RCA for Issue #3.
- I verified every fix by reproducing the bug first (direct service calls in a Python shell against the seeded DB), then re-running after the change, rather than trusting that a passing test meant the bug was understood.

---

## Codebase Map

Mixtape is a small Flask + SQLAlchemy JSON API. It uses the **application-factory** pattern (`create_app`) and a strict **route → service** split.

### Main files and their roles

- **`app.py`** — Flask app factory. Creates the `SQLAlchemy` `db` object, configures the SQLite URI (`mixtape.db`), registers four blueprints under URL prefixes (`/songs`, `/playlists`, `/users`, `/feed`), and calls `db.create_all()`. The `db` instance defined here is imported everywhere else. (The brief's warning about `python app.py` causing a double-import is because that path re-runs the factory outside the intended import order — always launch with `FLASK_APP=app:create_app flask run`.)

- **`models.py`** — SQLAlchemy models. Entities: **User, Tag, Song, ListeningEvent, Rating, Playlist, Notification**. Plus three association tables:
  - `friendships` — symmetric many-to-many (rows inserted in both directions on seed).
  - `song_tags` — song ↔ tag many-to-many.
  - `playlist_entries` — playlist ↔ song many-to-many **with an explicit `position` integer**, `added_by`, and `added_at`. So songs in a playlist have an ordered position, not just insertion order.
  - Notes: a rating is its own `Rating` row (unique per `(user_id, song_id)`), *not* a column on Song. A `Notification` has a `notification_type`, a free-text `body`, a `read` flag, and belongs to one recipient `user_id`. `User.listening_streak` and `User.last_listened_at` are denormalized onto the user row.

- **`routes/`** — thin HTTP layer. Each route parses input, calls exactly one service function, and formats the JSON response / error. No business logic lives here.
  - `songs.py` — `/songs/search`, `/songs/<id>`, `POST /songs/<id>/rate`, `POST /songs/<id>/listen`.
  - `playlists.py` — create, get metadata, `GET /<id>/songs`, `POST /<id>/songs`.
  - `users.py` — user profile, `GET /<id>/streak`, `GET /<id>/notifications`, mark-notification-read.
  - `feed.py` — `GET /feed/<id>/listening-now`, activity feed.

- **`services/`** — all business logic. One file per feature area:
  - `streak_service.py` — records a `ListeningEvent` and updates `listening_streak` based on calendar-day gaps.
  - `feed_service.py` — "Friends Listening Now" (recency-filtered) and the general activity feed.
  - `search_service.py` — song search by title/artist.
  - `notification_service.py` — creating notifications, adding a song to a playlist (+notify), rating a song, reading notifications.
  - `playlist_service.py` — playlist creation and ordered song retrieval.

- **`seed_data.py`** — drops and rebuilds the DB with 5 users, established friendships, 13 songs deliberately split into **0-tag, 1-tag, and 3-tag** groups (the 3-tag songs are what expose Issue #3 at the SQL level), 3 playlists, recent + old listening events, streaks, and one pre-existing "song added to playlist" notification (so you can see the *working* notification pattern when investigating Issue #4).

- **`tests/`** — pytest, in-memory SQLite per test. Starter tests exist for streaks, search, and playlists (several intentionally fail until the bugs are fixed). I added `test_feed.py` and `test_notifications.py`.

### Data flow example — rating a song and (now) notifying the sharer

1. `POST /songs/<song_id>/rate` with JSON `{user_id, score}` hits `rate()` in `routes/songs.py`.
2. The route validates presence of `user_id`/`score` and calls `notification_service.rate_song(user_id, song_id, int(score))`.
3. `rate_song()` validates the score range (1–5), loads the `Song` and the rater `User`, then either updates the existing `Rating` (unique per user+song) or inserts a new one, and commits.
4. **(After my Issue #4 fix)** if `song.shared_by != user_id`, it calls `create_notification(user_id=song.shared_by, type="song_rated", body=...)`, which inserts a `Notification` row for the original sharer and commits.
5. The route serializes the `Rating` via `to_dict()` and returns `201`.

The recipient later reads it through `GET /users/<id>/notifications` → `get_notifications()`.

### Patterns I noticed

- **Every route delegates immediately to a service.** Routes do parsing + response shaping only; all logic is in `services/`. So a broken endpoint is almost always a broken service function — matches the README's guidance.
- **Timestamps are stored UTC-aware** (`datetime.now(timezone.utc)`), but `update_listening_streak` defensively re-attaches `tzinfo` to `last_listened_at` in case a naive value comes back from SQLite — a hint that date/time boundary logic is a sensitive area (Issues #1 and #2 both live there).
- **`to_dict()` on each model is the single serialization point.** Notably `Song.to_dict()` loads `tags` via the `Song.tags` relationship — which is why the manual `song_tags` join in search was redundant (Issue #3).

---

## Root Cause Analyses

### Issue #1 — My listening streak keeps resetting

**1. How I reproduced it.**
The starter test `tests/test_streaks.py::test_streak_increments_on_sunday` failed out of the box: listening Saturday then Sunday produced streak `1` instead of `2`. I confirmed the same in a shell by calling `update_listening_streak(user, saturday)` then `update_listening_streak(user, sunday)` with fixed dates (2024-06-15 Sat, 2024-06-16 Sun).

**2. How I found the root cause.**
Route `GET /users/<id>/streak` → `streak_service.get_streak` just reads the stored value, so the write path is where the damage happens: `record_listening_event` → `update_listening_streak`. Reading that function, the increment branch was `elif days_since_last == 1 and today.weekday() != 6:`. The `!= 6` jumped out as a hard-coded day-of-week guard with no reason to exist in "consecutive day" logic. I confirmed `datetime.weekday()` returns **6 for Sunday**.

**3. The root cause.**
The consecutive-day branch required `today.weekday() != 6`. Because `weekday()` returns 6 on Sundays, any streak update made on a Sunday skipped the increment branch and fell through to the `else`, which sets `listening_streak = 1`. So a user who listened Saturday and again Sunday had their whole streak thrown away and restarted at 1 — exactly kenji's "12 → 1 on Sunday" report. Monday then counted normally (2), because Monday's `weekday()` is 0.

**4. The fix & side-effect check.**
Removed the `and today.weekday() != 6` guard so the branch is just `elif days_since_last == 1:`. Side effects checked: all five streak tests pass, including new-user start (1), consecutive increment (2), same-day no-double-count, and reset-after-skipped-day. The reset case still works because a 2-day gap has `days_since_last == 2`, which correctly hits the `else`. `file: services/streak_service.py`.

---

### Issue #2 — Friends Listening Now shows people from yesterday

**1. How I reproduced it.**
In a shell I gave a friend (darius) a single `ListeningEvent` timed to **11pm the previous calendar day** (≈6 hours before "now") and called `get_friends_listening_now(nova.id)`. darius appeared in the "listening now" list even though his only listen was yesterday.

**2. How I found the root cause.**
Route `GET /feed/<id>/listening-now` → `feed_service.get_friends_listening_now`. The recency filter is `ListeningEvent.listened_at >= cutoff`, and `cutoff = datetime.now(timezone.utc) - RECENT_THRESHOLD` with `RECENT_THRESHOLD = timedelta(hours=24)`. That is a **rolling 24-hour window**, not "today."

**3. The root cause.**
"Listening now" was defined as "within the last 24 hours" rather than "this calendar day." A listen at 11pm is only ~10 hours old at 9am the next morning, so it stays inside the 24h window and keeps showing as "listening now" until 11pm rolls around again — precisely nova's complaint that yesterday-evening activity hangs around until the same time the next day.

**4. The fix & side-effect check.**
Changed `cutoff` to the **start of the current UTC day**: `datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)`, and removed the now-unused `RECENT_THRESHOLD`/`timedelta` import. Boundary check on both sides: a friend with a listen at today 00:30 still appears; a friend whose only listen was 11pm yesterday is excluded. I intentionally left `get_activity_feed` untouched — its docstring says it is *not* recency-filtered (it returns the most recent N regardless of date), so it should not use a cutoff. `file: services/feed_service.py`. Regression test: `tests/test_feed.py`.

---

### Issue #3 — The same song keeps showing up twice in search

**1. How I reproduced it (and the twist).**
First attempt: `search_songs("Anthem")` returned the 3-tag song **once**, and `tests/test_search.py` passed unmodified — the bug did *not* reproduce through the normal path. That's a real finding, not a dead end. I then reproduced the underlying cause directly: counting the raw joined rows for the same query returned **3** rows (one per tag). So the fan-out is real in SQL; SQLAlchemy's legacy `Query.all()` collapses the duplicate rows back to a single `Song` object via the identity map, which masks it in this particular query style.

**2. How I found the root cause.**
Route `GET /songs/search` → `search_service.search_songs`. The query does `.outerjoin(song_tags, Song.id == song_tags.c.song_id)` but the `WHERE` only filters `Song.title`/`Song.artist` — the join is never used for filtering. A one-to-many join against `song_tags` produces one row per tag. The moment it clicked was seeing that `Song.to_dict()` already loads tags via the `Song.tags` relationship, so the join served no purpose at all.

**3. The root cause.**
The query joined the `song_tags` association table for no reason. Each matching song was multiplied by its tag count at the SQL level (3-tag song → 3 rows, 2-tag → 2, 0/1-tag → 1). Any consumer that iterates raw rows — or any refactor to the newer `select(...).scalars().all()` style, which does **not** auto-uniquify — surfaces the exact duplicates simone reported ("Crown Heights Anthem ... three times"). The current ORM `Query.all()` happens to hide it, so the code was one refactor away from a user-visible regression.

**4. The fix & side-effect check.**
Removed the redundant `outerjoin(song_tags, ...)` entirely (and the now-unused `Tag`/`song_tags` imports). The search filters only on title/artist and tags are populated separately in `to_dict()`, so nothing is lost. After the fix: raw and ORM results agree at one row per song, `search_songs("Anthem")` still returns the song with all three tags (`["rap","hip-hop","boom bap"]`), and all five search tests pass. I chose removing the join over slapping on `.distinct()` because the join was the actual defect — `.distinct()` would only paper over it. `file: services/search_service.py`.

---

### Issue #4 — Notified on playlist-add but not on rating

**1. How I reproduced it.**
In a shell: recorded the sharer's notification count, had another user `rate_song(rater_id, song_id, 5)` on a song the sharer had shared, then re-read notifications. Count went **0 → 0**. The `Rating` row was saved (the score persisted), but no notification was ever created — matching aaliya's report.

**2. How I found the root cause.**
Both flows live in `notification_service.py`, which made the comparison easy. `add_to_playlist()` ends with `create_notification(user_id=song.shared_by, type="song_added_to_playlist", ...)` guarded by `if song.shared_by != added_by_user_id`. `rate_song()` validates, saves/updates the `Rating`, commits — and then just `return rating`. There is no `create_notification` call anywhere in it.

**3. The root cause.**
This is an architectural omission, not a typo: `rate_song()` simply never notifies. The rating persists (which is why the score shows on the song), but because the notification step is missing, the sharer is never told — for anyone, every time, no delay. The seed data ships a working `song_added_to_playlist` notification specifically so the correct pattern is visible for comparison.

**4. The fix & side-effect check.**
After the commit that saves the rating, added the mirror of the playlist pattern: `if song.shared_by != user_id: create_notification(user_id=song.shared_by, notification_type="song_rated", body=f"{rater.username} rated your song '{song.title}' {score} stars.")`. Side effects checked: rating a song now creates exactly one `song_rated` notification for the sharer; **rating your own shared song creates none** (the `shared_by != user_id` guard, matching how `add_to_playlist` avoids self-notifying); the playlist-add path is untouched. `file: services/notification_service.py`. Regression test: `tests/test_notifications.py`.

---

### Issue #5 — The last song in a playlist never shows up

**1. How I reproduced it.**
Starter tests `test_playlist_returns_all_songs` (expected 5, got 4) and `test_playlist_returns_songs_in_order` (expected 5 titles, got 4) failed out of the box. I confirmed via `get_playlist_songs(playlist_id)` on the seeded "Friday Energy"-style playlist that the count was always one short and the missing entry was the highest-position one.

**2. How I found the root cause.**
Route `GET /playlists/<id>/songs` → `playlist_service.get_playlist_songs`. The query correctly joins `playlist_entries`, filters by playlist, and orders ascending by `position`. The defect is the very last line: `return [song.to_dict() for song in songs[:-1]]`.

**3. The root cause.**
The `[:-1]` slice drops the final element of the position-ordered list — i.e., the highest `position`, which is always the most recently added song. A 7-song playlist returns 6, and when a new song is appended (new highest position), the previously-last song is no longer last and reappears, while the brand-new one becomes the hidden one. That is darius's exact "always hides exactly one song: the last one added" description.

**4. The fix & side-effect check.**
Changed `songs[:-1]` to `songs`. Boundary check: the multi-song playlist now returns all songs in correct position order, and `test_empty_playlist_returns_empty_list` still passes (an empty list stays empty — the old slice happened to return `[]` for empty too, so no regression there). `file: services/playlist_service.py`.

---

## Verification Summary

- Full test suite: **17 passed** (`pytest tests/`), including the 3 starter tests that failed pre-fix and the 4 new regression assertions.
- App boots with `FLASK_APP=app:create_app flask run` and responds at `http://127.0.0.1:5000` (note: on this Mac, port 5000 was occupied by AirPlay Receiver, so I verified on 5001). `GET /users/<kenji>/streak` → `{"streak": 12}`, `GET /songs/search?q=Anthem` → `count: 1` with tags intact.

## Commits (one per fix, on `bugfix/mixtape`)

```
fix: remove Sunday exclusion from streak increment logic          (Issue #1)
fix: scope Friends Listening Now to the current calendar day       (Issue #2)
fix: stop duplicating multi-tag songs in search results            (Issue #3)
fix: create a notification when a song is rated                    (Issue #4)
fix: return the last song in a playlist                            (Issue #5)
test: add regression tests for feed recency and rating notifications
```

## Regression tests referenced

- `tests/test_feed.py` — Issue #2 (yesterday-evening listen excluded; today's listen included).
- `tests/test_notifications.py` — Issue #4 (rating notifies sharer; self-rating does not).
- The starter suite already covered Issues #1 (`test_streak_increments_on_sunday`), #3 (`test_search_no_duplicates_multi_tag_song`), and #5 (`test_playlist_returns_all_songs`).
