# syntax=docker/dockerfile:1
# Spark image of the streaming and table maintenance jobs: Spark with the Iceberg runtime,
# the Nessie SQL extensions and the Iceberg AWS bundle (S3FileIO, used against MinIO).
# The versions are checked together; see docs/02-architecture.md §12 before changing one.
FROM apache/spark:4.1.4-scala2.13-java21-python3-ubuntu

ARG MAVEN=https://repo1.maven.org/maven2

# Each jar is pinned by its SHA-256: the build fails if Maven Central serves other bytes.
ADD --chmod=644 \
    --checksum=sha256:3123c3798af642dd537230923548e013ef41cc28b6626e5225808cf5670a0f82 \
    ${MAVEN}/org/apache/iceberg/iceberg-spark-runtime-4.1_2.13/1.12.0/iceberg-spark-runtime-4.1_2.13-1.12.0.jar \
    /opt/spark/jars/
ADD --chmod=644 \
    --checksum=sha256:dd7e49ffa4ac9b215bed846581991259e3aec9bb2fa08d6cec029c46cd66d957 \
    ${MAVEN}/org/apache/iceberg/iceberg-aws-bundle/1.12.0/iceberg-aws-bundle-1.12.0.jar \
    /opt/spark/jars/
ADD --chmod=644 \
    --checksum=sha256:1ec3aa76a10466fdaeadc3a810b0f024619c0ef697473277f8366dd9a0cc16c0 \
    ${MAVEN}/org/projectnessie/nessie-integrations/nessie-spark-extensions-4.1_2.13/0.110.1/nessie-spark-extensions-4.1_2.13-0.110.1.jar \
    /opt/spark/jars/

# The base image has no conf directory: create it traversable, or Spark silently skips
# spark-defaults.conf (COPY --chmod would give the new directory the file's mode).
USER root
RUN install -d -m 0755 /opt/spark/conf
COPY --chmod=644 conf/spark-defaults.conf /opt/spark/conf/spark-defaults.conf

# The base image runs as the unprivileged `spark` user; keep it that way.
USER spark
WORKDIR /opt/spark/work-dir
