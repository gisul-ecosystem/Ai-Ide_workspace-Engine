# Ruby with Bundler, RSpec (plus its JUnit formatter), Minitest and RuboCop on the base workspace image.
#   docker build -f workspace/languages/ruby/Dockerfile -t aaptor/aiws-workspace-ruby:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ruby-full build-essential libyaml-dev \
    && rm -rf /var/lib/apt/lists/* \
    && gem install --no-document bundler rspec rspec_junit_formatter minitest minitest-reporters rake rubocop ruby-lsp
COPY workspace/languages/ruby/rubocop.yml /opt/aiws/rubocop.yml
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions Shopify.ruby-lsp
COPY --chown=coder:coder workspace/languages/ruby/settings.json /opt/aiws/settings.d/ruby.json
# The project's gems install into the work volume (GEM_HOME), and the gems in this image stay
# visible (GEM_PATH): ruby-lsp builds its own bundle at start-up and needs them offline.
ENV GEM_HOME=/home/coder/work/.cache/gems \
    GEM_PATH=/home/coder/work/.cache/gems:/var/lib/gems/3.3.0:/usr/lib/ruby/gems/3.3.0 \
    PATH=$PATH:/home/coder/work/.cache/gems/bin \
    AIWS_LANGUAGE=ruby
