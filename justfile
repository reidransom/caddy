build image="ghcr.io/reidransom/caddy:local":
	docker buildx build --platform linux/amd64,linux/arm64 --load --tag {{quote(image)}} .

smoke image="ghcr.io/reidransom/caddy:local":
	python3 scripts/smoke.py {{quote(image)}}

test:
	PYTHONPATH=scripts python3 -m unittest discover -s tests
