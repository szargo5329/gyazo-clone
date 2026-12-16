# Judge spot checks

The judge (`JUDGE_PROMPT`, same model as the overview) decides only one thing: does the overview
claim something that isn't in the facts? A model grading a model can be wrong, so five of its
grades are checked by hand on the first green run, and again after **any change to the judge
prompt**. The reviewer checks that a new entry exists.

How: download the run's `eval-results` artifact, and for five cases in `run.json` compare
`overview` with the case's `facts` in `labels.yaml`. Include every judge `FAIL`, up to five, and
fill up with passes from the hard categories.

| Date (UTC) | Run ID | Case | Judge | By hand | Agree? | Note |
|---|---|---|---|---|---|---|
| _pending: first green run_ | | | | | | |
