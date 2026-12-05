-- 040 (PER-364): a run can work on an existing pull request. ``pr_head`` is that PR's head
-- branch on the remote, the one branch the run pushes to (its local branch is still its own
-- ``resonant/r<n>-…``); ``pr_number``/``pr_url`` are set from the PR when the run starts, and
-- ``base_sha`` is the PR's head commit then, so "changes" are the commits on top of it.
-- ``pushed`` is how many such commits the run pushed (known once its PR is checked). NULL
-- for every run that opened its own PR, and for every run before this.
ALTER TABLE runs ADD COLUMN pr_head TEXT;
ALTER TABLE runs ADD COLUMN pushed INTEGER;
