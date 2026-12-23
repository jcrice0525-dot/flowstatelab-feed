# FlowStateLab Frontier Signal feed

Source for the "Frontier Signal" news feed on https://flowstatelab.si.

- `posts.json` - feed data (schema: generatedAt, maxAgeDays, count, posts[] with id, publishedAt, tag, topic, headline, excerpt, thumbnail, thumbnailSource, permalink). Thumbnail paths are relative to posts.json (`thumbnails/<file>.webp`); the site resolves them against the FEED_URL.
- `thumbnails/` - 720x720 webp thumbnails.
- `extra-posts.json` - LinkedIn posts by Jeremy that round12-log.json does not track (late-night posts, manual posts, the Dec 22 Elon Davos post). Add any future untracked post here.
- `id-overrides.json` - maps share IDs recorded in the log to the real activity IDs.
- `sync_feed.py` - rebuilds the feed, refreshes the site's bundled fallback, commits, and pushes to `origin` when configured.

Daily command:

    python3 /workspace/flowstatelab-feed/sync_feed.py

Status (Dec 22, 2026): built and committed locally only. Not yet published, because no public
GitHub repo could be created or pushed from the box (gh is not logged in, and the GitHub
connector cannot create repos or commit files). Once a public repo exists and a remote is added:

    git -C /workspace/flowstatelab-feed remote add origin https://github.com/<owner>/flowstatelab-feed.git
    python3 /workspace/flowstatelab-feed/sync_feed.py

then set FEED_URL in the site's assets/js/feed.js to
https://raw.githubusercontent.com/<owner>/flowstatelab-feed/main/posts.json and ship a new zip.
