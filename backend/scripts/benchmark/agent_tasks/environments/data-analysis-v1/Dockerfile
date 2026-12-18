FROM enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox@sha256:6328d7fd2f0ff0b4c147c3d05b3df1ce331f4a482eb6e550ecd64ed1fcf906e7
# An optional matching wheel in the build context supports offline builds.
RUN --mount=type=bind,target=/deps if ls /deps/duckdb-*.whl >/dev/null 2>&1; then export PIP_NO_INDEX=1; fi; \
    python -m pip install --no-cache-dir --disable-pip-version-check \
    --only-binary :all: --find-links=/deps --require-hashes --no-deps -r /deps/requirements.lock \
    && python -c "import duckdb, openpyxl; assert openpyxl.__version__ == '3.1.5'"
