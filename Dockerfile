FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive
ENV ANDROID_HOME=/opt/android-sdk
ENV ANDROID_SDK_ROOT=/opt/android-sdk
ENV BUILD_TOOLS_VERSION=34.0.0
ENV PLATFORM_VERSION=android-34
ENV PATH="${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/build-tools/${BUILD_TOOLS_VERSION}:${PATH}"

# Install Java 17 + utilities (no Gradle needed — lightweight for Render Free Tier)
RUN apt-get update && apt-get install -y --no-install-recommends \
    openjdk-17-jdk-headless \
    curl \
    unzip \
    zip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Download Android Command-Line Tools
RUN mkdir -p "${ANDROID_HOME}/cmdline-tools" \
    && curl -fsSL https://dl.google.com/android/repository/commandlinetools-linux-15859902_latest.zip -o /tmp/cmdline-tools.zip \
    && unzip -q /tmp/cmdline-tools.zip -d "${ANDROID_HOME}/cmdline-tools" \
    && mv "${ANDROID_HOME}/cmdline-tools/cmdline-tools" "${ANDROID_HOME}/cmdline-tools/latest" \
    && rm -f /tmp/cmdline-tools.zip

# Accept licenses and install only required SDK components
RUN yes | sdkmanager --licenses > /dev/null \
    && sdkmanager "platforms;${PLATFORM_VERSION}" "build-tools;${BUILD_TOOLS_VERSION}" \
    && rm -rf "${ANDROID_HOME}/.temp"

# Generate signing keystore for APK signing
RUN mkdir -p /opt/keys \
    && keytool -genkeypair \
        -keystore /opt/keys/wqy-release.keystore \
        -storepass wqyandroid \
        -keypass wqyandroid \
        -alias wqykey \
        -keyalg RSA \
        -keysize 2048 \
        -validity 10000 \
        -dname "CN=APK GAME WQY, OU=GameBuilder, O=WQY, L=Bangkok, ST=TH, C=TH"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .
COPY static ./static

ENV PORT=10000
EXPOSE 10000

# Single worker saves RAM on Render Free Tier (512 MB)
CMD ["sh", "-c", "gunicorn --workers 1 --threads 2 --timeout 180 --bind 0.0.0.0:${PORT} server:app"]
