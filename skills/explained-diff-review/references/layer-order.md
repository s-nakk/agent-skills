# Layer order

Reviewers understand a change the way a request travels: from the screen the user touches, through the API boundary and the application logic, down to storage and external systems. Present groups, files, and hunks in that order so the reader always knows what calls what and how far the change reaches.

## Layer taxonomy

The taxonomy is generic. Map the project's own structure onto it; do not invent project-specific layers.

| Key | Rank | Label (ja / en) | Typical members |
|---|---|---|---|
| `presentation` | 10 | 画面 / UI | Pages, routes, screens, components, view models, templates, styles that change behavior |
| `client_data` | 15 | 画面のデータ取得 / Client data access | API clients, hooks, stores, query definitions, generated client types, client-side validation schemas |
| `api` | 20 | API 境界 / API boundary | Endpoints, controllers, route handlers, request and response DTOs, OpenAPI, GraphQL resolvers, authorization at the boundary |
| `application` | 30 | アプリケーション / Application | Services, use cases, command and query handlers, orchestration, transactions, mappers between boundary and domain |
| `domain` | 40 | ドメイン / Domain | Entities, aggregates, value objects, domain rules, specifications, domain events |
| `persistence` | 50 | 永続化 / Persistence | Repositories, data access objects, ORM mappings, migrations, SQL, stored procedures, indexes |
| `infrastructure` | 60 | 基盤・外部連携 / Infrastructure | External service clients, messaging, email, storage, dependency registration, middleware, background jobs |
| `config` | 70 | 設定・ビルド / Configuration and build | Settings files, environment files, CI and build definitions, package manifests, containers |
| `tests` | 80 | テスト / Tests | Unit, integration, and end-to-end tests, fixtures, test helpers |
| `docs` | 90 | ドキュメント / Documentation | Design documents, ADRs, READMEs, changelogs, images used by documents |
| `other` | 100 | その他 / Other | Anything that does not fit; use sparingly and explain in the group |

Assignment rules:

- Assign by the role the file plays in this change, not by its folder name alone. A shared helper edited so that a repository can filter rows belongs to `persistence` for this review.
- Every changed file gets exactly one layer. When the role is unclear, choose `other` and explain in the group text; never omit a file.
- Generated code follows the layer of its consumer. A generated API client is `client_data`; a generated migration is `persistence`.
- A function or job that a queue message starts and that only forwards the message to a handler is `infrastructure` (background jobs), not `api`. The step that puts the message on the queue then reads before it, in the order the flow runs.
- Tests are `tests` even when they sit next to production code. Documentation and images used by documentation are `docs`. Build, CI, and settings are `config`.
- Use `order` on a file when call order inside one layer matters, for example page before component, or repository before the migration that supports it. Without `order`, files in the same layer sort by path.

## Ordering rules

The build script enforces these; author the review knowing they apply.

- Groups are ordered by the smallest layer rank among their hunks. Ties keep the authored order.
- Files inside a group follow the group's `reading_order` (call order: each callee right after its caller) when it is given. Files it leaves out, and all files of a group without it, are ordered by layer rank, then `order`, then path.
- Hunks of one file keep their position in the file. The file list inside a group follows the same order.

Layer order alone puts a callee in a lower layer after every other file of its caller's layer, so a reader who meets a call has to scroll down past unrelated files to find the method and back up to continue. Inside a group, give `reading_order` so the story follows the calls. Between groups, if the natural reading order differs from the layer order, adjust the grouping rather than the order. The usual cause is one group that holds two flows: the layer sort then interleaves them (the second flow's trigger lands between the first flow's handler and its storage). Give each flow its own group, as `SKILL.md` describes.
