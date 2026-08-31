FROM python:3.12-alpine

WORKDIR /app

# ipmitool is only used on server boards that hide fans behind a BMC; it is
# inert without /dev/ipmi0 mounted in.
RUN apk add --no-cache ipmitool

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY cpuinfo ./cpuinfo

ENV PYTHONUNBUFFERED=1 LISTEN_PORT=8787
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ['LISTEN_PORT']+'/healthz').status==200 else 1)"

CMD ["python", "-m", "cpuinfo"]
