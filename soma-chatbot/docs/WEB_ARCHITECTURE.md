# SOMA web interface: architecture and how to extend it

```
browser (soma/web/static)  ->  web core (soma/web/app.py)  ->  ChatSession (soma/session.py)
        feature modules            feature routers               GEPER client, VCF, comparison, model
```

No build step and no front-end framework: plain ES modules served by the Python app.

## Adding an integration

Nothing in the core needs editing.

1. Write a Python module with a `Feature` object (see `soma/web/features/__init__.py`):

```python
from pathlib import Path
from fastapi import APIRouter
from soma.web.features import Feature

router = APIRouter(prefix="/api/lims", tags=["lims"])

@router.get("/orders")
def orders():
    return {"orders": []}

feature = Feature(
    id="lims", title="LIMS", router=router,
    static_dir=Path(__file__).parent / "static", ui="/ext/lims/lims.js",
)
```

2. In `static/lims.js`, export `setup(ctx)` and register what the feature shows:

```js
export function setup(ctx) {
  const { registry, h } = ctx;
  registry.panels.add({ id: 'lims', title: 'LIMS', order: 60, render: () => h('p', null, 'No orders.') });
}
```

3. Enable it before starting SOMA:

```powershell
$env:SOMA_WEB_EXTRA_FEATURES = "my_package.lims:feature"
```

`SOMA_WEB_FEATURES` (comma-separated) limits which built-in features load: `system,geper,files,compare,reports,voice`.

## Extension points (`ctx.registry`)

| Slot | Adds | Item shape |
|---|---|---|
| `panels` | Case-sheet section | `{ id, title, order, step?, state?(ctx), hint?(ctx), render(ctx) }` |
| `statusItems` | Top-bar chip | `{ id, order, render(ctx) }` |
| `banners` | Notice above the thread | `{ id, order, render(ctx) }` |
| `composerActions` | Button by the message box | `{ id, icon, label, order, run(ctx) }` |
| `suggestions` | First-screen card | `{ id, icon, title, text, order, run(ctx) }` |
| `commands` | Slash command | `{ id, usage?, description, run(ctx, args) }` |
| `settings` | Settings section | `{ id, title, order, render(ctx) }` |
| `accountItems` | Sidebar footer | `{ id, order, render(ctx) }` |
| `dropHandlers` | Dropped files | `{ id, accepts(file), handle(ctx, file) }` |
| `errorActions` | Button on an error toast | `{ id: errorCode, label, run(ctx, error) }` |
| `renderers` | New message content | `registry.renderers.set(type, (part, ctx, message) => Node)` |

## Conventions

- **Messages are typed parts**, for example `{"type": "comparison", "data": {...}}`. A new kind of result needs only a server-side part and a renderer.
- **Errors** are `SomaError(message, code=...)`; the browser receives `{"detail", "code"}`.
- **Never use `innerHTML`.** Build elements with `ctx.h`; text from the model, files or GEPER stays text.
- **State** is per browser session and in memory. Use `Depends(get_workspace)` and `Depends(get_conversation)` from `soma/web/deps.py`.
- **Writes** must send the header `X-SOMA: 1`; `ctx.api` does this.
- **Model tools:** add with `soma_agent.TOOL_REGISTRY.add(name, description, parameters, handler, label=...)`.

## Security model

The server listens on this computer only and has no user accounts of its own. GEPER access always uses the signed-in person's GEPER session. Do not expose it to a network without an approved HTTPS proxy and an access control layer.
