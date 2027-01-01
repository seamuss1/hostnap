# hostnap with simulated machines, to try it out. Nothing in it is real, and it is not meant for
# running hostnap: see demo.py. From the folder above this one:
#
#   docker build -f packaging/demo/Dockerfile -t hostnap-demo .
#   docker run --rm --name hostnap-demo -p 127.0.0.1:8080:8080 hostnap-demo
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
RUN useradd --system --create-home hostnap
COPY src/hostnap /usr/share/hostnap/hostnap
COPY packaging/demo/demo.py /usr/share/hostnap/demo.py
RUN printf '#!/bin/sh\nexec python -m hostnap "$@"\n' > /usr/local/bin/hostnap \
 && chmod -R a+rX /usr/share/hostnap && chmod 755 /usr/local/bin/hostnap \
 && python -m compileall -q /usr/share/hostnap
ENV PYTHONPATH=/usr/share/hostnap PYTHONUNBUFFERED=1 HOSTNAP_SERVER=/home/hostnap/demo/api.sock
USER hostnap
WORKDIR /home/hostnap
EXPOSE 8080
CMD ["python", "/usr/share/hostnap/demo.py"]
