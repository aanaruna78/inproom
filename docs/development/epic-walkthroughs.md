# Epic walkthroughs: E03 and E04

For the person who accepts the epics INPROOM-6 (E03) and INPROOM-7 (E04). Each step says what to do and what must happen. The last column names the automated test of the same behaviour.

**Setup:** `make migrate`, then start the API, worker and web app. Use a project with one Confluence space, one Jira project and one Git repository selected (the local fake providers are enough), a project admin, a viewer, and a user of another tenant. Paths are under `/v1/projects/{id}`.

## E03: from a document to trustworthy evidence

| # | Do | Must happen | Test |
|---|---|---|---|
| 1 | As admin, `POST /documents` with a PDF. Read `/content/upload/…/revisions/1/raw` | 201; the bytes are identical to the file | `test_an_uploaded_pdf_is_stored_versioned_and_parsed` |
| 2 | Read `…/revisions/1/document` after the worker ran. Tables: upload a Markdown file with a table | Sections with anchors (per page for a PDF), and tables | `test_a_parsed_upload_is_served_with_anchors_and_tables` (it uses a Markdown table) |
| 3 | Upload a damaged PDF; read `/content/parse-failures` | Listed with a code and what is wrong | `test_failed_parses_are_visible_with_their_code_and_recover_when_fixed` |
| 4 | `PUT /documents/{id}` with `If-Match: "1"`, then again with the same bytes and `"2"` | Revision 2 with parent 1; identical bytes add nothing | `test_replace_needs_the_current_revision_and_identical_bytes_add_nothing` |
| 5 | Sync the Confluence space | Each page is a revision with exact bytes and lineage | `test_confluence_pages_become_revisions_with_exact_bytes_and_lineage` |
| 6 | `GET /code/search` for a function name | A hit with file, line and commit, and its owners | `test_hits_are_commit_pinned_citations_with_owners` |
| 7 | `POST /provenance/resolve` with a section of the page | Source, revision, trust, freshness; unknown fields are listed, not invented | `test_a_confluence_page_and_its_section`, `test_unknown_metadata_is_listed_never_invented` |
| 8 | The same citations as the other tenant's user | `NOT_FOUND`, the same as for an item that does not exist | `test_another_tenants_citations_resolve_as_not_found` |
| 9 | As the viewer, `POST /documents` | 403 | `test_only_authoring_roles_change_documents` |
| 10 | `DELETE /documents/{id}`, then read it | 409 `DELETED` at once; the lineage stays | `test_delete_withholds_the_content_and_is_idempotent` |
| 11 | Read `/knowledge/changes` | Each change once, in order | `test_item_changes_are_recorded_once_in_order` |

## E04: from evidence to search, graph and memory

| # | Do | Must happen | Test |
|---|---|---|---|
| 1 | `GET /knowledge/index` | Chunks embedded, nothing pending, the active model named | `test_status_and_a_safe_model_switch` |
| 2 | `POST /knowledge/retrieve` with an issue key and a phrase from a page | Cited, explained passages; identical text once | `test_hybrid_fuses_dedupes_caps_and_explains` |
| 3 | The same with a question the project does not cover | `evidence.status` is `insufficient`, with a reason | `test_supported_hits_or_an_explicit_insufficient_verdict` |
| 4 | Pause a source and repeat step 2 | Nothing from that source | `test_withheld_superseded_and_paused_content_is_never_retrieved` |
| 5 | `GET /graph/nodes`, then one node | Jira issues and their edges, each with evidence | `test_jira_issues_become_nodes_and_validated_edges` |
| 6 | Reject an edge, `POST /knowledge/reindex` `{"scope": "chunks", "reason": "…"}` (a reason is required), read again | It stays rejected | `test_review_decisions_apply_at_once_and_survive_rebuilds` |
| 7 | `GET /graph/trace` from an issue | Its supporting documents; never through hidden content | `test_an_issue_traces_to_its_supporting_documents`, `test_trace_never_passes_through_or_reaches_hidden_content` |
| 8 | `POST /memory/snapshots` twice | 201, then 200 with the same version | `test_versions_are_created_once_and_audited` |
| 9 | Delete a document named in the snapshot, read the snapshot | Its line is withheld and counted | `test_an_old_snapshot_never_shows_what_became_hidden` |
| 10 | `POST /memory/snapshots/{version}/verify` | Reports reproducible, or the drift | `test_diff_and_verify` |
| 11 | In the web app, open Knowledge: search, open a result, see the graph and its table | Results are cited and explained, and open the cited revision | `knowledge.spec.ts` |
| 12 | Open the same page as the other tenant's user and as a non-member | Not found | `knowledge.spec.ts`: "another tenant and non-members see not found" |

## Limits

- Providers are local fakes; nothing here has run against real Confluence, Jira or Git services.
- Text in scanned PDFs is not read (no OCR).
- The built-in embedder is not a language model. Ranking quality with a hosted one is not measured here.
