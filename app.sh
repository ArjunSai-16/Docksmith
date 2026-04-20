#!/bin/sh
echo "Hello from docksmith!"
echo "APP_ENV = $APP_ENV"
touch /tmp/containerfile.txt
echo "Wrote /tmp/containerfile.txt inside container"
