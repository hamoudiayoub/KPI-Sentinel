# infra/compose

`docker-compose.yml` with the `core`, `lake`, `platform`, `obs` and `all` profiles (plus `tools`, for one-off containers such as `spark`), and `.env.example` (ports, dummy credentials, placeholder for the LLM key). After pulling a change that adds variables to `.env.example`, copy the new lines into your `.env`: `make up` names any missing one.

```bash
cp infra/compose/.env.example infra/compose/.env   # once; adjust ports if they are taken
make up PROFILE=core                               # start and wait until healthy
make up PROFILE=lake                               # the lakehouse alone, without Kafka
make ps                                            # status and health
make test-integration                              # checks against the running stack
make down                                          # stop, keeping the data
```

Operations and troubleshooting: [docs/runbooks/local-environment.md](../../docs/runbooks/local-environment.md).
