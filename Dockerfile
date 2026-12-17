# rust is the latest debian image with latest rust preinstalled
FROM rust

# python3, make, openssl and rsync for the build caching tests
RUN apt-get update && apt-get install -y shellcheck python3 make openssl rsync
RUN cargo install -f typos-cli
