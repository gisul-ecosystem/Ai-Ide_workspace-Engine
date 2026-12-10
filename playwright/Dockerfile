# Runs the admin's hidden Playwright tests against the candidate's frontend during evaluation.
# It never holds the candidate's code: it shares only the app container's network.
#   docker build -t aaptor/aiws-playwright:dev playwright
FROM mcr.microsoft.com/playwright:v1.65.2-noble
WORKDIR /opt/aiws/pw
RUN npm init -y >/dev/null \
 && npm install --no-audit --no-fund --omit=dev @playwright/test@1.65.2 \
 && npm cache clean --force \
 && chmod -R a+rX /opt/aiws /ms-playwright
COPY playwright.config.mjs /opt/aiws/pw/playwright.config.mjs
COPY aiws-playwright.sh /usr/local/bin/aiws-playwright
RUN chmod 755 /usr/local/bin/aiws-playwright
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    NODE_PATH=/opt/aiws/pw/node_modules \
    PATH=$PATH:/opt/aiws/pw/node_modules/.bin
WORKDIR /home/coder/work
