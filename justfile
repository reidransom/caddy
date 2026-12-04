build image="caddy-dns:local":
	docker buildx build --platform linux/amd64,linux/arm64 --load --tag {{quote(image)}} .

smoke image="caddy-dns:local":
	python3 scripts/smoke.py {{quote(image)}}

test:
	PYTHONPATH=scripts python3 -m unittest discover -s tests
