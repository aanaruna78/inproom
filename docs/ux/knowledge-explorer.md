# Knowledge Explorer (INPROOM-36, UX-04)

`/projects/{id}/knowledge`, linked from the project page as **Knowledge**. Anyone who can read the project can use it. It shows only what the project may see now: withheld items never appear, not even by title.

## Panes

| Pane | Shows |
|---|---|
| **Browse** | Sources with sync health and data-as-of; items by kind, by title (25 per page); every memory snapshot (10 per page) |
| **Search and relationships** | Cited search; the selected item's graph and the table of its links |
| **Inspector** | The revision, when it was retrieved and indexed, freshness and reasons, access scope, supporting documents, and the original |

Below 1100px, Browse and Inspector become collapsible sections. Dark mode follows the system; density is a link in the breadcrumb. Every selection is a URL, so any view can be bookmarked or shared. Pages work without client-side JavaScript.

## Trace an item to its supporting documents

1. Search, or choose an item in Browse. Until requirements exist (E07), start from a Jira epic or story.
2. Read **Supporting documents** in the Inspector. Each entry lists the steps that lead to it, with the evidence and freshness of each step.
3. Open one, check its freshness and reasons, then **Open original source**.

A trace follows links in either direction for up to 2 steps, shortest first, at most 20 documents. `GET /v1/projects/{id}/graph/trace?key=&depth=1..3&limit=` returns the same data. `types=` (repeatable) traces to other items instead: `confluence_page`, `document`, `attachment`, `jira_issue`, `code_file`.

**Not followed:** links that only group items, namely shared owner, commit, component or version, and the Confluence page tree. Following them would make almost everything support everything. They still appear in the graph and the table. A document related only through one of them is not listed as supporting.

## Read the results

- **Not enough evidence** means the project does not support an answer. The reason says whether nothing exists, nothing matched, or your filters removed it ([retrieval.md](../operations/retrieval.md)).
- **Semantic search is unavailable** means the results come from keyword matching only.
- A result opens the revision it cites. If the item has changed since, it is marked `superseded`.
- **Change seen by INPROOM** is when INPROOM retrieved the current revision, not the provider's edit time.

## When something fails

Each pane reports its own failure, with a trace id when the API gave one and a **Try again** link; the rest of the page stays usable. A failed read is never shown as an empty result.

## Read the graph

- **Solid:** stated by the source or confirmed. **Dashed:** inferred from text. **Dotted:** added by a person. Dashed boxes are references to things this project does not hold.
- At most 24 neighbours are drawn. The table always lists every link, 20 per page, sortable by link, item, how it is known, and confidence.
- Freshness in the table is that of the item stating the link.

## Verification

`make e2e` runs `apps/web/e2e/knowledge.spec.ts`: the journey, unauthorized users, empty project, large graph, a real embedding outage, a stale source, every read failing, snapshot paging, tracing from Jira, and an axe check of every state in light and dark at 1440, 1280, 820 and 390px. CI does not run the browser tests. An automated check does not replace testing with screen-reader users (INPROOM-107).
