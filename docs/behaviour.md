# What the turn does with knowledge, files, filters and settings

These results come from `e2e/kb_matrix.py`, run against three targets:
- the **proxy**, in front of an unmodified Open WebUI 0.14.0 (`dev`, 2026-12-07);
- the **pipe**, installed on that same instance;
- the **fork's `POST /api/v1/responses`**, on the same `dev` with that route added.

The model is `deepseek/deepseek-v4.1-flash` through OpenRouter, with native function calling.

All three run the same Open WebUI pipeline, so they behave the same. Where a case is not fully reliable, the model is
the reason: it decides which built-in tool to call.

## How knowledge reaches the model (native function calling)

With native function calling, Open WebUI does not paste knowledge into the prompt. The model gets built-in tools and
decides what to read:
- `list_knowledge`, `query_knowledge_files`, `grep_knowledge_files`, `search_knowledge_files` and `view_file` for
  knowledge;
- `list_chat_files` for files attached to the chat;
- `search_notes` for notes;
- `search_chats` and `view_chat` for past chats;
- `search_memories` for memories.

What those tools can reach:
- the model's knowledge bases;
- the knowledge bases and files attached to the request (`files`), or to an earlier message of the chat;
- the chat's project folder;
- what the user can access, always checked.

## Results

| Case | Proxy | Pipe | Responses | What happens |
|---|---|---|---|---|
| The model's own knowledge base | ✓ | ✓ | ✓ | `query_knowledge_files` / `grep_knowledge_files` |
| The model's 2nd knowledge base | ✓ | ✓ | ✓ | |
| Both of the model's bases in one answer | ✓ | ✓ | ✓ | |
| A base the model doesn't have, not given | not found | not found | not found | The knowledge tools stay within the model's bases and the attached ones |
| Model base + a 2nd base attached in the request (`files: [{type: collection, id}]`) | ✓ | ✓ | ✓ | The attached base joins the model's |
| Model base + attached base, both needed | ✓ | ✓ | ✓ | |
| Attached base, then a follow-up turn without it | ✓ | ✓ | ✓ | Files of earlier messages stay readable (`view_file`) |
| Base model (no knowledge) + attached base | ✓ | n/a | ✓ | The pipe offers workspace models unless `MODEL_IDS` says otherwise |
| Model base + a single attached file (`files: [{type: file, id}]`) | 3/4 | 2/4 | 0/4 | Unreliable: the model must think of `list_chat_files`. The fork's runs route on the same instance: 1/4 |
| Same, with the model's `file_context` capability on | 3/3 | 3/3 | 3/3 | The file's text is pasted into the prompt: no tool needed |
| A file in no base, not given | not found | not found | not found | |
| A project folder holding the file (`folder_id`) | ✓ | ✓ | ✓ | `view_file` on the folder's file |
| Full-context knowledge (`context: full`) | ✓ | ✓ | ✓ | Ignored in native mode: tools are still used |
| A user attaches the admin's private base | refused | refused | refused | Access is checked; nothing leaks |
| A user asks about the admin's private base | refused | refused | refused | |
| The model's filter: inlet | ✓ | ✓ | ✓ | Rewrites the question |
| The model's filter: outlet that changes `output` | ✓ | ✓ | ✓ | Shows in the answer |
| The model's filter: outlet that changes only `content` | not shown | not shown | not shown | As in the chat UI, which shows `output` first |
| `tool_ids: []` | ✓ | ✓ | ✓ | The model's tools are removed |
| A user, with the admin's tool on the model, not shared | refused | refused | refused | The tool is dropped. The model then used another tool and made up a code |
| The same tool shared with the user | ✓ | ✓ | ✓ | |
| The user's own system prompt (Settings > General) | ✓ | ✓ | ✓ | |
| A system message (or `instructions`) in the request | ✓ | ✓ | ✓ | Replaces the user's system prompt |
| `features.memory: true` | ✓ | ✓ | ✓ | `search_memories` |
| `features` without `memory` | memory on | memory on | memory on | The user's setting, else the admin's default |
| `features.memory: false` | off | off | off | But see below |

The "Model base + a single attached file" row counts tries: proxy 3 out of 4, pipe 2 out of 4, Responses 0 out of 4.
The pipe's count is after its fix.

## Things to know

- **Past chats can leak answers.** `memory: false` turns memories off, but the model can still search the user's past
  chats (`search_chats`, `view_chat`). In the tests it found an answer there.
  - To keep runs independent (QA evaluation, for example), turn the Chats built-in tool off in the model's settings,
    or delete the chats (`chat_retention: "delete"`).
- **Attached single files are not always read.** Without `file_context`, whether an attached file is read depends on
  the model. If a file must be used, turn the model's `file_context` capability on, or put the file in a knowledge
  base.
- **Unshared tools fail silently.** A tool a user can't access is dropped silently, and the model may improvise
  without it. Share the model's tools with the users of the model.
