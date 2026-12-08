-- 041 (PER-366): the pull requests a run with no repo opened (``runner.scratch_github: write``:
-- a cross-repo run pushes its own new branches and opens one PR per repo). A JSON list of
-- {"repo": "owner/name", "number": 12, "url": "https://github.com/owner/name/pull/12"}, plus
-- "merged": "<merge commit sha>" for one a run started with merge merged itself; in the order
-- found. NULL for every other run and every run before this.
ALTER TABLE runs ADD COLUMN opened_prs TEXT;
