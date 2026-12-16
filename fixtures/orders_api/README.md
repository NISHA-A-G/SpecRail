# Orders API fixture

A small, dependency-free orders service used for SpecRail qualification and
integration. SpecRail never runs against this directory directly: `specrail qualify`
copies it into a temporary standalone Git repository and commits it there.

- `src/orders_api/schemas.py` — `Order`, `PageRequest`, `Page`
- `src/orders_api/repository.py` — in-memory storage, stable ordering, offset pagination
- `src/orders_api/service.py` — `list_orders` and the paged `export_csv`
- `src/orders_api/time_utils.py` — UTC helpers, including half-open day bounds

Build the test image (it contains pytest only, never the project):

```bash
docker build -t specrail-orders-api-test:latest fixtures/orders_api
```

Run the baseline on the host with `cd fixtures/orders_api && python -m pytest`.
