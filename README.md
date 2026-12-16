# owui-ui-parity-api

Ask an [Open WebUI](https://github.com/open-webui/open-webui) model through an OpenAI-compatible API and get the same
answer the chat UI would give.

When you chat in Open WebUI, the browser and the server work together. The server runs the tool loop, and the answer
uses the model's tools, its knowledge bases, the built-in tools (notes, knowledge, memory, web search…), the filters
and your settings.

Calling `POST /api/chat/completions` with an API key gets none of that by default. The client receives the first
tool call and must run it itself, and the knowledge bases and built-in tools are not used.

Open WebUI documents a workaround: start a chat turn, then poll the chat. It works, but every client has to rebuild
it, together with the defaults the UI adds to each message. Each time an admin gives a model a new default tool or
filter, every client must be updated to match.

This project does that work once. It comes in two interchangeable forms:

|                          | **Proxy** (`src/`)                    | **Pipe** (`pipe/ui_parity_pipe.py`)                        |
|--------------------------|---------------------------------------|------------------------------------------------------------|
| What it is               | A small service in front of Open WebUI | An Open WebUI Function, installed by an admin             |
| Endpoint                 | `POST <proxy>/v1/chat/completions`    | `POST <owui>/api/chat/completions`                         |
| Model id                 | the Open WebUI model id               | `ui_parity.<model id>`                                     |
| Talks to Open WebUI over | its public REST API only              | its internal Python API                                    |
| Open WebUI upgrades      | usually keeps working                 | may need an update when Open WebUI's internal code changes |
| Who can set it up        | any user, with their own API key      | an admin, who installs it                                  |

Neither form needs any change to Open WebUI. Both were tested against an unmodified Open WebUI 0.14.0 (the `dev`
branch of 2026-12-07); see [Testing](#testing).

Background: [open-webui#35869](https://github.com/open-webui/open-webui/issues/35869) asked for a server-side route,
and the maintainers declined it. Running tools server-side with the UI's settings is now tracked as part of Responses
API support, in [open-webui#26700](https://github.com/open-webui/open-webui/issues/26700).

## What a request does

Each request becomes a saved chat turn, exactly as if you had typed it in the UI:

1. **Defaults.** The model's defaults are applied the way the UI applies them:
   - its tools, default filters and machine;
   - its default features, such as web search or image generation, when the model supports them and the admin has
     turned them on.

   Your own settings are applied too: your memory setting, your system prompt and your parameters (Settings >
   General). When you continue a chat, the chat's own settings apply as well.
2. **The turn.** The chat is created, or continued, and Open WebUI runs the turn server-side, tool loop included.
3. **The answer.** The final answer comes back as an OpenAI `chat.completion`, or as a stream of chunks. Its usage
   adds up every model call in the turn.

The chat stays in Open WebUI, where you can read it, continue it or share it, unless you ask for it to be archived
or deleted.

Prompt variables such as `{{USER_NAME}}` and `{{CURRENT_DATE}}` are filled in as the UI fills them.

## Proxy

**Install and run** (`pip install` with the same Git URL also works):

```bash
uvx --from git+https://github.com/runyournode/owui-ui-parity-api owui-ui-parity-api
```

Or with Docker:

```bash
docker build -t owui-ui-parity-api .
docker run -p 8000:8000 -e OWUI_URL=http://openwebui:8080 owui-ui-parity-api
```

**Send a request:**

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $OWUI_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "my-rag-model", "messages": [{"role": "user", "content": "What does our travel policy say about trains?"}]}'
```

Any OpenAI client works, for example `OpenAI(base_url='http://localhost:8000/v1', api_key=OWUI_API_KEY)`.
`GET /v1/models` lists the caller's models.

**Credentials.** Each caller uses their own Open WebUI API key or token. The proxy stores no credentials, and each
request runs as its caller, with that caller's access rights.

**Configuration** (environment variables):

| Variable              | Default                 | Meaning                                                                                       |
|-----------------------|-------------------------|-----------------------------------------------------------------------------------------------|
| `OWUI_URL`            | `http://localhost:8080` | Open WebUI's address                                                                          |
| `OWUI_API_KEY_HEADER` | `authorization`         | How the proxy forwards your key to Open WebUI. The default sends `Authorization: Bearer <key>`, what a standard Open WebUI reads. Change it only if the Open WebUI admin set `CUSTOM_API_KEY_HEADER`: the proxy then sends the raw key (no `Bearer`) under that header name |
| `HOST`, `PORT`        | `0.0.0.0`, `8000`       | Where the proxy listens                                                                       |
| `MAX_CONCURRENT_RUNS` | `32`                    | How many turns one proxy process follows at once; beyond that, requests get 429               |
| `RUN_TIMEOUT`         | `900`                   | Seconds a non-streamed request waits for its turn; after that the turn is stopped (504)       |
| `TIMEZONE`            | the host's              | Time zone for date variables, when the user has none set                                      |
| `REDIS_URL`           | none                    | Needed when you run several proxy replicas, so they share their locks                         |
| `CACHE_TTL`           | `60`                    | How many seconds models, config and user details stay cached                                  |

## Pipe

**Install.** An admin installs `pipe/ui_parity_pipe.py` as a Function with the id `ui_parity`, then turns it on.
To install it, use Admin Panel > Functions > Import, or click `+` and paste the file.

**Models.** Each workspace model then also appears as `ui_parity.<model id>`, at the next refresh of the model list.
The `MODEL_IDS` valve can choose other models instead.

**Register the models.** Then register each `ui_parity.<model id>` (Admin Panel > Settings > Models, or
`python e2e/install_pipe.py <url> <admin email> <password>`, which installs the pipe and does it):
- **give it the target model's access.** Open WebUI lets users other than admins use only registered models. The turn
  still checks the user's access to the target model.
- **turn the `file_context` capability off.** Otherwise Open WebUI pastes the text of attached files into the message
  before the pipe sees it, and the turn saves that text as the user's message. With it off, the files reach the turn
  as attachments, as in the chat UI.

**Send a request:**

```bash
curl http://localhost:8080/api/chat/completions \
  -H "Authorization: Bearer $OWUI_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "ui_parity.my-rag-model", "messages": [{"role": "user", "content": "What does our travel policy say about trains?"}]}'
```

**Renamed fields.** Open WebUI removes some fields from a request before a pipe sees it, so the pipe reads two of
them under other names:

| Usual field        | Send it to the pipe as |
|--------------------|------------------------|
| `chat_id`          | `run_chat_id`          |
| `background_tasks` | `run_background_tasks` |

`tool_ids`, `files`, `features`, `variables`, `folder_id` and `filter_ids` keep their names: the pipe reads them from
the request metadata, where Open WebUI moves them.

## Request fields

**Standard fields.** The usual Chat Completions fields work as expected: `messages`, `stream`,
`stream_options.include_usage`, `temperature`, `max_tokens` and so on.

- Client-side `tools` and `tool_choice` are refused: Open WebUI's own tools run instead.
- If the client sends a whole conversation (several messages), the earlier messages are saved as the chat's history,
  then the last message is answered.
- Images (`image_url` parts) are attached the way the UI attaches them.

**Open WebUI fields.** These go in the request body. With the OpenAI SDKs, pass them in `extra_body`.

| Field                      | Meaning                                                                                                             |
|----------------------------|---------------------------------------------------------------------------------------------------------------------|
| `chat_id`                  | Continue this chat; send only the new message. With the pipe: `run_chat_id`                                         |
| `chat_retention`           | What happens to the chat once answered: `keep` (the default), `archive` or `delete`                                 |
| `chat_title`               | A new chat's title (a continued chat keeps its own). Without it, Open WebUI generates one if the user's settings or `background_tasks` ask for it; otherwise the chat takes the first 30 characters of its first user message |
| `folder_id`, `folder_path` | The folder to save the chat in. `folder_path` (for example `"api/reports"`) creates any missing folders             |
| `include_output`           | Adds `output` to the response: the turn's reasoning, tool calls, tool results and messages, as Responses API items. When streaming, they arrive as `output_item` events |
| `tool_ids`, `features`, `filter_ids`, `files`, `params`, `variables` | Work as in the UI, and replace the model's defaults                       |
| `background_tasks`         | Which titles, tags and follow-ups to generate (`{}` for none). With the pipe: `run_background_tasks`               |

**Response.** Responses also include `chat_id` and `message_id`. If a client leaves a stream, the turn keeps running
in Open WebUI, and the reply can be read in the chat later.

**Errors:**

| Status | When                                                                                                         |
|--------|--------------------------------------------------------------------------------------------------------------|
| 400    | The request can't be run by this API                                                                         |
| 409    | A reply is still running in the chat                                                                         |
| 409    | The model needed something only a person can give, such as a tool approval or an answer to its question. The call stays in the chat, waiting |
| 429    | The proxy is busy                                                                                            |
| 502    | The turn ended in an error                                                                                   |
| 401, 403, 404 | Open WebUI's own errors, passed through unchanged                                                     |

## Examples

**Valid requests.** All go to `POST http://localhost:8000/v1/chat/completions` with
`Authorization: Bearer $OWUI_API_KEY` and `Content-Type: application/json`. The pipe takes the same bodies at
`POST <owui>/api/chat/completions`, with the [renamed fields](#pipe).

One question — the model's tools, knowledge bases and filters run before the answer comes back:

```json
{"model": "my-rag-model", "messages": [{"role": "user", "content": "What does our travel policy say about trains?"}]}
```

Continue a chat — send only the new message, it is saved in the chat:

```json
{"model": "my-rag-model", "chat_id": "01jd...", "messages": [{"role": "user", "content": "And for planes?"}]}
```

Stream with usage and the turn's tool calls, saved under a folder, archived once answered:

```json
{"model": "my-rag-model", "messages": [{"role": "user", "content": "Compare the two policies."}],
 "stream": true, "stream_options": {"include_usage": true}, "include_output": true,
 "folder_path": "api/reports", "chat_retention": "archive"}
```

Nothing kept — the chat is deleted once answered:

```json
{"model": "my-rag-model", "messages": [{"role": "user", "content": "Say hello."}], "chat_retention": "delete"}
```

Titles — without `chat_title`, the chat takes the first 30 characters of the question, unless a title task runs.
`background_tasks` follows the user's settings by default; `{}` asks for no title, no tags and no follow-ups, and
`{"title_generation": true}` asks Open WebUI to title the chat:

```json
{"model": "my-rag-model", "messages": ["..."], "background_tasks": {}}
{"model": "my-rag-model", "messages": ["..."], "background_tasks": {"title_generation": true}}
```

**Invalid requests.** These are refused with a 400 and the message shown; no turn runs:

| Sent | Refusal |
|------|---------|
| no `"model"` | `model is required.` |
| `"tools": [...]` or `"tool_choice": ...` | `Client-side tools are not supported here: pass tool_ids to use Open WebUI tools.` |
| an assistant message with `tool_calls` | `Client-side tool calls are not supported here: Open WebUI runs the model tools itself.` |
| `"messages": []`, or missing | `messages must be a non-empty list.` |
| the last message is not a user message | `The last message must be a user message.` |
| an image in a non-user message | `Only user messages can carry images.` |
| `"chat_retention": "keepforever"` | `chat_retention must be one of: keep, archive, delete.` |
| `"folder_path": "a//b"` or an empty name | `folder_path must be folder names separated by "/".` |
| a body that is not JSON | `The body must be JSON.` |

## Limitations

- **Text only.** Only text answers come back in `content`. Files or images the turn produced stay in the chat; with
  `include_output`, their tool calls and results appear in `output`.
- **No browser.** Tools that need a browser cannot run, because there is none. This includes the client-side code
  interpreter and tools that call the browser.
- **No client-side tools.** `tools` in the request is refused: use Open WebUI tools instead.
- **Proxy with user status off.** If Open WebUI has user status turned off (`ENABLE_USER_STATUS=false`), the proxy
  cannot learn the caller's name or time zone. Prompt variables then fall back to `Unknown` and to `TIMEZONE`,
  unless the client sends them in `variables`.

## Testing

**Unit tests.** They test the proxy against a fake Open WebUI: `uv run pytest`.

**End to end.** These checks run against a real Open WebUI and model provider:

```bash
python e2e/fixtures.py http://localhost:8080 admin@example.com 'password' <base model id> [<knowledge id>]
python e2e/install_pipe.py http://localhost:8080 admin@example.com 'password'    # only for the pipe
OWUI_API_KEY=sk-... python e2e/check.py proxy --base http://localhost:8000/v1 --owui http://localhost:8080
OWUI_API_KEY=sk-... python e2e/check.py pipe --owui http://localhost:8080
```

All 12 checks pass for both the proxy and the pipe:
- a tool created by an admin;
- a tool created by a regular user, streamed;
- a knowledge base;
- the built-in notes tools;
- a conversation kept by the client;
- continuing a chat;
- archiving and deleting;
- a title and a folder;
- 8 runs creating the same folder at once;
- two follow-ups to the same chat at once;
- a client leaving a stream;
- bad requests.

**promptfoo.** [promptfoo](https://promptfoo.dev) runs `examples/promptfoo/promptfooconfig.yaml`. It asks four
questions that need Open WebUI's tools or knowledge, through three routes:

| Route                            | Result on Open WebUI 0.14.0 |
|----------------------------------|-----------------------------|
| the proxy                        | 4/4                         |
| the pipe                         | 4/4                         |
| the plain `/api/chat/completions` | 0/4                        |

**Knowledge, filters and settings.** `e2e/kb_fixtures.py`, `e2e/settings_fixtures.py` and `e2e/kb_matrix.py`
check what the three implementations do with several knowledge bases, attached knowledge, files and folders, access
rights, filters, memory and user settings. See [docs/behaviour.md](docs/behaviour.md).

**By hand.** `examples/curl.sh` sends a few requests you can try yourself.

## License

Apache-2.0
