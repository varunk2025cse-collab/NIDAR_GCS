# ArduPilot SITL test environment (docs/STAGE_G_SITL_TEST_PLAN.md). SIMULATION ONLY.
#
# Holds: ArduCopter 4.6.3 built here from the official source, the GCS's Python
# packages, and a throwaway PostgreSQL/PostGIS. It holds no project files and no
# secrets: run.ps1 mounts the few folders it needs, read-only, with no network.
#
# The simulator is installed WITHOUT permission to execute. Starting it is a
# separate, approved step (test stage G1).

# ---------------------------------------------------------------- simulator
FROM ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f AS source
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates git g++ gcc make python3 python3-pip python3-setuptools pkg-config \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install --no-cache-dir empy==3.3.4 pexpect==4.9.0 future==1.0.0 lxml==5.3.0
# The tag names the release; the commit pins it (the version D1 flies).
ARG ARDUPILOT_TAG=Copter-4.6.3
ARG ARDUPILOT_COMMIT=92b0cd788ec29406f26c6f9c31d5ceedbd1cc538
# Large downloads: a dropped connection is tried again; what arrives is checked
# by git against the pinned commit.
RUN git config --global http.version HTTP/1.1 && git init --quiet /ardupilot && cd /ardupilot \
    && git remote add origin https://github.com/ArduPilot/ardupilot.git \
    && for i in 1 2 3 4 5 6; do \
         git fetch --quiet --depth 1 origin "refs/tags/$ARDUPILOT_TAG:refs/tags/$ARDUPILOT_TAG" \
           && break; sleep 5; done \
    && git checkout --quiet "$ARDUPILOT_TAG" \
    && test "$(git rev-parse HEAD)" = "$ARDUPILOT_COMMIT"
# Only the modules a SITL build uses. The build record lists the rest with "-".
RUN cd /ardupilot && for m in modules/waf modules/mavlink modules/lwip modules/gtest \
      modules/gbenchmark modules/DroneCAN/DSDL modules/DroneCAN/dronecan_dsdlc \
      modules/DroneCAN/libcanard modules/DroneCAN/pydronecan; do \
         ok=no; for i in 1 2 3 4 5 6; do \
           git submodule --quiet update --init --recursive --depth 1 "$m" && ok=yes && break; \
           sleep 5; done; \
         [ "$ok" = yes ] || { echo "could not fetch $m"; exit 1; }; done

FROM source AS simulator
WORKDIR /ardupilot
ARG JOBS=6
RUN git config --global --add safe.directory '*' \
    && ./waf configure --board sitl --no-submodule-update > /tmp/configure.log \
    && ./waf -j"$JOBS" copter > /tmp/build1.log \
    && sha256sum build/sitl/bin/arducopter | cut -d' ' -f1 > /tmp/first.sha256
# A second build from scratch: the same source must give the same program.
RUN ./waf distclean > /dev/null \
    && ./waf configure --board sitl --no-submodule-update > /dev/null \
    && ./waf -j"$JOBS" copter > /tmp/build2.log \
    && sha256sum build/sitl/bin/arducopter | cut -d' ' -f1 > /tmp/second.sha256
RUN mkdir -p /out \
    && install -m 0444 build/sitl/bin/arducopter /out/arducopter \
    && install -m 0444 Tools/autotest/default_params/copter.parm /out/copter.parm \
    && { echo "tag: $(git describe --tags --exact-match)"; \
         echo "commit: $(git rev-parse HEAD)"; \
         echo "local changes: $(git status --porcelain --untracked-files=no | wc -l)"; \
         echo "compiler: $(g++ --version | head -1)"; \
         echo "sha256: $(cat /tmp/first.sha256)"; \
         echo "sha256 second build: $(cat /tmp/second.sha256)"; \
         echo "submodules:"; git submodule status --recursive; } > /out/build-record.txt \
    && chmod 0444 /out/build-record.txt

# ------------------------------------------------------------------ runtime
FROM python:3.12-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base
RUN echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/80retries \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates postgresql-common \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && sed -i 's/^#\?create_main_cluster.*/create_main_cluster = false/' /etc/postgresql-common/createcluster.conf \
    && apt-get install -y --no-install-recommends postgresql-18 procps \
    && rm -rf /var/lib/apt/lists/*
# The GCS is tested with PostGIS 3.6.2 only. The package index has moved on to
# 3.7, so it comes from PostgreSQL's own archive, pinned by hash.
ARG PGDG=https://apt-archive.postgresql.org/pub/repos/apt/pool/main/p/postgis
ADD --checksum=sha256:4dc6534e9697ee228ac246795863fc3500ede3eab3f05eb4a6d9681ca95e5d9b \
    ${PGDG}/postgresql-18-postgis-3_3.6.2%2Bdfsg-1.pgdg13%2B1_amd64.deb /tmp/deb/postgis.deb
ADD --checksum=sha256:4b79f5f7470cf05c65a86498b47eb129aa3de9aacd948762eced47448ae1e434 \
    ${PGDG}/postgresql-18-postgis-3-scripts_3.6.2%2Bdfsg-1.pgdg13%2B1_all.deb /tmp/deb/scripts.deb
RUN apt-get update \
    && apt-get install -y --no-install-recommends /tmp/deb/postgis.deb /tmp/deb/scripts.deb \
    && dpkg-query -W 'postgresql-18*' && rm -rf /var/lib/apt/lists/* /tmp/deb
COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir -r /tmp/requirements.lock

FROM base
COPY --from=simulator /out /opt/sitl
COPY entry.sh /usr/local/bin/entry.sh
RUN sed -i 's/\r$//' /usr/local/bin/entry.sh && chmod 0755 /usr/local/bin/entry.sh \
    && useradd --create-home --uid 1000 gcs
USER gcs
ENTRYPOINT ["/usr/local/bin/entry.sh"]
