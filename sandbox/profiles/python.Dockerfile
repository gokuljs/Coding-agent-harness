RUN npm-22 install --global --prefix /usr/local pyright@1.1.405 \
    && npm-22 cache clean --force \
    && python3.12 -m pip install --no-cache-dir ruff==0.14.3 pytest==8.4.2
