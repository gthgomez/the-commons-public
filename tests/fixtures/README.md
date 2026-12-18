# Legacy SQLite fixture provenance

`baseline_e5cc059_staged.sqlite` was created by checking out the original,
verified commit `e5cc059db019` and running its CLI with the bundled demo
configuration:

```sh
mkdir -p tests/fixtures
PYTHONPATH=src python -m commons_lab cycle \
  --stop-after propose \
  --db tests/fixtures/baseline_e5cc059_staged.sqlite \
  --config config/researchers.json
```

The run is offline and contains only the repository's deterministic demo
artifacts and researcher configuration; it contains no credentials or private
user data. The fixture is opened and resumed by the migration regression test.
