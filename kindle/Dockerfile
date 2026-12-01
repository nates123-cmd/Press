# Python for the loop, the ssh client for the copy to the Kindle. Nothing else.
FROM python:3.12-alpine
RUN apk add --no-cache openssh-client
COPY sender.py /app/sender.py
CMD ["python", "-u", "/app/sender.py"]
