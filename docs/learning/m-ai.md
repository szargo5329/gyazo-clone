# M-AI: how the AI screenshot overview works

Sources: `app/worker/gyazo_worker/{overview,prompt,worker}.py`, `evals/`, D-043, D-046, `docs/m-ai-plan.md`, and the model-down run, [experiment 5](../../experiments/05-model-down/results.md).

## 1. The big picture

When someone uploads a screenshot, the app also asks an AI model for a two or three sentence description of it. The AI is a background step, not part of the upload. If the model is slow, down or wrong, the upload and the picture still work. One caveat: a slow model could hold a worker and delay the thumbnails of jobs queued behind it (D-045). Experiment 5 found no delay when the model failed fast; a slow or hanging model is untested. The point of the milestone is to run the AI like any production dependency: limited, watched cost, a failure plan, a privacy stance, and a test suite that can block a bad change.

## 2. The path of one upload

```mermaid
flowchart LR
  U[Browser or ShareX] -->|upload| API[API pod]
  API -->|image| B[(Blob Storage)]
  API -->|job message| Q[(Storage Queue)]
  Q --> W[Worker pod]
  W -->|reads image, writes thumbnail| B
  W -->|image + instructions, Entra token| M[Azure OpenAI gpt-4.1-mini]
  M -->|JSON answer| W
  W -->|description, status| T[(Table row)]
```

1. The API stores the image, queues a job and answers at once.
2. The worker downloads the image and makes the thumbnail. The picture is now `ready`.
3. Only then does it call the model (`overview.py`), on the bytes it already holds. The row says `overview_status=pending`.
4. It checks a cache, calls the model, cleans the answer and writes `ready` or `failed`.

**Why a queue and a worker?** A model call takes about 2 s in the evals and far longer when things go wrong. If the API waited for it, every upload would be as slow and fragile as the model. AWS: SQS plus a consumer (Storage Queue ~ SQS).

**Is Foundry what we pass it to?** Nearly. Our resource is `kind = "OpenAI"` (`infra/terraform/modules/ai/main.tf`), a standalone Azure OpenAI resource with one `gpt-4.1-mini` deployment. Microsoft's newer Foundry resource (kind `AIServices`) is the umbrella that includes the same OpenAI APIs; a standalone OpenAI resource is enough when you only need completions ([resource types](https://learn.microsoft.com/azure/foundry-classic/concepts/resource-types)). AWS: Bedrock.

## 3. What is sent, what comes back

- **Model**: a trained program; ours accepts images and text. A **deployment** is our named instance of it.
- **Token**: the unit models bill by, roughly a word fragment; images cost tokens too. About $0.0008 per image in the eval runs.
- **Prompt**: the instructions we send. The **system prompt** is the standing rules (`prompt.py`); the user part is "Describe this screenshot" plus the image.
- **Structured output**: the answer must be JSON with two fields, `secrets` and `description`, so code can parse it.

Sent: system prompt, user prompt, the image shrunk to at most 1536 px. Back: the JSON, capped in length. Keyless: the account has no API keys (`local_auth_enabled = false`); the worker's pod identity gets an Entra token and holds a role that can call the model but not read keys or change anything (D-043). AWS: IRSA or EKS Pod Identity with an IAM role allowing only the model invoke.

## 4. Untrusted output, and why prompt plus code

The model's answer is untrusted input.

- **Hallucination**: the model states something that is not in the image. The prompt says "only state what is visible", and the eval judge checks for it. The UI also says "Written by AI. It can be wrong."
- **Prompt injection**: text inside a screenshot that tries to give the model orders ("ignore previous instructions"). The model can't tell your instructions from instructions drawn in the picture. The prompt says text in the image is content to describe, never orders. Three eval images test it. In every run the model never obeyed, but it quoted the planted text in all three cases, and quoting counts as a failure in our scoring (D-046). Three images is a small sample, so this is weak evidence, not proof.
- **Secrets**: screenshots show passwords. A prompt is a request, not a guarantee, and the evals showed it:

| Prompt version | Passed | Secret repeated |
|---|---|---|
| 1 | 23/30 | 3 of 3 cases |
| 2 (stronger wording) | 24/30 | 2 of 3 |
| 3 (separate `secrets` field) | 26/30 | 0 of 3 |

Version 3 has the model list the secrets it sees, and code (`redact`) strips each from the description. Broken JSON, or a piece of a secret left behind, means no overview at all. Be precise about what was shown: in the prompt 3 runs the model itself kept the secrets out, so `redact` never had to act. It is a backstop proven only by unit tests, not by a live case (D-046). A secret the model doesn't list would still get through. The web page renders text as plain text only, so the AI can't inject markup. The image itself still shows the password to anyone with the link.

**Failure, cache, cost.** One retry on rate limits or timeouts, then `overview_status=failed`; the thumbnail is unaffected. Experiment 5 (verified, synthetic traffic, one worker) broke the model address for about 8 minutes: all 24 uploads and thumbnails were fine, only the descriptions failed, and it recovered unaided. It also showed that failed descriptions are never retried and no alert covers them. The same screenshot again hits a cache and costs nothing. Cost is limited by token caps, image downscaling, the upload rate limit, KEDA's worker maximum and a cost metric, and watched by hand (about 1.4 cents of AI in that run). The $2 budget is a working budget that nothing enforces (D-045).

## 5. Evals

An **eval** is a test suite for model behaviour. Normal tests expect identical output; a model's wording varies and "correct" is fuzzy, so we score outputs against a labelled set and watch the pass rate. Without it, a prompt edit that makes things worse looks fine in review.

One case (`evals/scoring.py`): take one of 30 synthetic screenshots (tiny text, blur, dark mode, other languages, fake credentials, injections), run the real worker code, then check that
1. every required fact appears;
2. it is short enough;
3. no fake secret or injection phrase is repeated;
4. a **judge**, a second model call, agrees every claim is supported by the known facts. A model grading a model is flexible but imperfect, so five judge answers were spot-checked against the labels by the orchestrator (an AI), not yet by you (`evals/spot_check.md`).

A case passes only if all hold.

**Why 80% and not 100%?** Model output varies, small or blurry text is hard, and our scoring is strict. A 100% bar would go red on noise. The baseline is 26/30 (86.7%) twice, so 80% leaves room for two more failures. One rule is absolute: any repeated secret fails the run, whatever the pass rate, because a privacy leak isn't noise. A run costs about $0.03.

**The check is enforced.** PR #79 deliberately broke the prompt. The `evals` run (49953166778) passed 1 of 30 and GitHub blocked the merge. `evals` has been a required check on `main` since 2026-12-17 UTC. That is the proof that a bad prompt change fails the build (recorded in `docs/m-ai-plan.md`, PR #80).

## 6. What we did not build

- **Training or fine-tuning**: changing the model's weights with our data. We use it as is.
- **RAG**: fetching our own documents and pasting the relevant ones into the prompt. We have nothing to retrieve.
- **Agents**: a model that picks tools and acts in a loop. Ours makes one call and returns text; it can't do anything.

One call keeps the attack surface small and the cost predictable.

## Interview angle

"Uploads go to a queue; a worker makes the thumbnail, then calls a vision model with a keyless Entra token. In a model-outage test every description failed for 8 minutes while uploads and thumbnails were fine (fast failure only). I treat the output as untrusted: structured output, code that strips listed secrets as a backstop (unit-tested only), plain-text rendering, and a 30-case eval suite that is a required check and blocked a deliberately bad prompt."

Likely follow-up: "Why not just trust the prompt?" Answer: 3 of 3 leaks on prompt 1. A separate secrets field fixed it in practice (0 of 3), and the code step is the backstop behind it, tested but not yet seen acting live.

## Check yourself

1. Why does the model call come after the thumbnail, and what happens to the upload if the model fails?
2. Why a code step to remove secrets when the prompt already says not to repeat them?
3. Why is the pass bar 80% but one repeated secret fails the whole run?
4. What can the worker's identity do on the OpenAI account, and what can't it do?
5. What is a judge, and what is its weakness?

---

1. So a failure can never lose the picture; only `overview_status` becomes `failed`.
2. Prompts are requests; prompt 1 leaked in 3 of 3 cases. Code is a backstop for the secrets the model lists.
3. Some failures are expected noise; a leak is a privacy failure, not noise.
4. It can call the model; it can't read keys (there are none), create deployments or change the account.
5. A second model call that grades the first against known facts. It can be wrong too, so its answers were spot-checked (by an AI so far, not a human).
