# hostnap with simulated machines, to try it out. Nothing in it is real, and it is not meant for
# running hostnap: see demo.py. From the folder above this one:
#
#   docker build -f packaging/demo/Dockerfile -t hostnap-demo .
#   docker run --rm --name hostnap-demo -p 127.0.0.1:8080:8080 hostnap-demo
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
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
