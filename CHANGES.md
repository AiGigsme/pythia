# Changes — package v9

Major rework of routing-folder mode. v8 used a multi-doc fallback chain
with strict prompts and pattern-matching miss detection — that approach
was fragile (small models found ways around the patterns) and worse,
the strict prompt made the model bail out faster than it should.

v9 replaces all of that with a SUMMARY.md indirection step.

## 7. Routing now uses a rich SUMMARY.md instead of one-line descriptions

When you point Routing Folder mode at a directory, the assistant now:

1. **Looks for `SUMMARY.md` in the folder.** If present, uses it as-is.
   This is hand-curated content you wrote yourself.
2. **Generates one if missing.** Makes one LLM call per document at
   load time to produce a 2-4 sentence topic-and-key-facts summary,
   then writes `SUMMARY.md` to disk so the next session is instant.
3. **Mixed mode.** If `SUMMARY.md` exists but is missing entries for
   some documents, only the missing ones are generated.

At query time the flow is:

1. Send query + SUMMARY.md to the LLM. Ask which file has the answer.
   (One LLM call.)
2. Load that file. Answer the question from it. (One LLM call.)
3. If the LLM picks NONE, fall through to `faq.md` as the safety net.
4. If the LLM picks `faq.md` directly, no extra safety-net step.
5. If no `faq.md` exists and the pick is NONE, reply honestly with
   "That's not covered in the documents."

Worst case: 2 LLM calls per query (down from up to 4 in v8).
Best case: same 2 calls (v8's best case was also 2 — router + content).

### Why this works better than v8

The old router saw only one-line descriptions like *"General questions,
FAQ, common customer inquiries, account access, and miscellaneous
policies not covered elsewhere"*. That one-liner didn't mention "company
history" specifically, so when a user asked "what is the company
history" the router returned NONE.

The new router sees the full hand-curated summary which explicitly
lists *"company history (founded 2008 in Jacksonville Florida, 850
customers)"*. Same query now routes correctly to faq.md on the
first try.

### What was removed

- The strict system prompt (`BUSINESS_STRICT_SYSTEM_PROMPT_TEMPLATE`)
  is no longer used in routing mode. The original prompt is back.
  The model can now answer naturally from the picked doc.
- The fallback chain that walked through every doc looking for hits.
  No more "Miss in operations.md, trying next…" UI messages.
- Pattern-based miss detection (`MISS_PHRASES`, `reply_looks_like_miss`).
  These functions still exist in the source but are no longer called
  from the main path — left in place in case a future feature needs
  them.

### Sample SUMMARY.md included

The `sample_data/` folder ships with a hand-written `SUMMARY.md` for
the four ACME Widgets SOPs. This is the format to model your own on:

```
## faq.md
2-4 sentences naming actual topics and key facts. Mention names,
numbers, policy specifics. The router LLM matches on this content.

## operations.md
Same shape. Be specific. "Lead times" alone is too vague — write
"lead times: 5-7 days standard, 3 weeks custom, 2-3 days rush".
```

Editing the sample SUMMARY.md and adding more facts to a section will
make routing more accurate for queries on that section's topic.

## Files changed since v8

- `voice_assistant_gui.py` — major: new prompts, new functions, rewrote
  the routing block, removed the strict prompt usage from main path.
- `assistant_tools.py` — unchanged.
- `voice_assistant.py` — unchanged.
- `sample_data/SUMMARY.md` — new file.

## Cumulative changes vs v5

1. Transcript saves no longer crash on datetime in tool_args
2. `open_or_search` accepts `url` and `query` aliases
3. Voice-dictated email addresses are normalized
4. ~~Routing falls back to faq.md when routed doc misses~~ (removed in v9)
5. Tool kwargs are centrally normalized via aliases + unknown-kwarg drop
6. ~~Fallback catches clarifying-question deflections~~ (removed in v9)
7. Routing uses a rich SUMMARY.md indirection instead of fallback chain

## Sanity check after install

```bash
cd ~/agentic-coder
python -c "import ast; ast.parse(open('assistant_tools.py').read()); ast.parse(open('voice_assistant_gui.py').read()); print('OK')"
python voice_assistant_gui.py
```

Then in the GUI:

1. Switch mode to **Routing Folder**, pick `sops/`.
2. The system message panel should say
   `"Loading document summaries..."` then
   `"Summary ready (4 entries)"`.
3. If you don't already have a `SUMMARY.md` in sops/, one gets
   generated and saved on this first load (one-time cost: ~4 LLM calls).
4. Try the queries that broke in earlier sessions:
   - *"what is the company history"* — should answer ACME founded 2008,
     not ask "which company?"
   - *"can I take a tour"* — should answer with the tour terms.
   - *"what's your phone number"* — should answer 904-555-0100.
   - *"what are your hours"* — should answer Mon-Fri 8 AM to 6 PM ET.

The route panel will show:
`Summary → faq.md` (or whichever doc was picked).

## If a query still doesn't route correctly

The sample SUMMARY.md is a good baseline but you'll want to edit it
when you add your own SOPs. Open `sops/SUMMARY.md` in a text editor
and add the missing topic words to the relevant section. The next
query that uses those words will route correctly. No code changes,
no regeneration needed.

If you delete `sops/SUMMARY.md`, the next folder load will regenerate
it from scratch using LLM calls. Useful when you've changed the SOPs
significantly.
