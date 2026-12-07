#!/usr/bin/env python3
"""Verify one CityLife seckill run against a local test stack."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import subprocess
import sys
from threading import Barrier
import time
from urllib.request import Request, urlopen


def request(port, path, method="GET", token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["authorization"] = token
    payload = json.dumps(body).encode() if body is not None else None
    call = Request(f"http://127.0.0.1:{port}{path}", payload, headers, method=method)
    with urlopen(call, timeout=5) as response:
        return json.load(response)


def redis(args, *command):
    process = subprocess.run(
        [args.redis_cli, "-h", "127.0.0.1", "-p", str(args.redis_port), "--raw", *command],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if process.returncode:
        raise RuntimeError(f"redis-cli {command[0]} failed (exit {process.returncode})")
    return process.stdout.strip()


def snapshot(args):
    voucher = args.voucher
    return {
        "stock": int(redis(args, "GET", f"seckill:stock:{voucher}")),
        "buyers": int(redis(args, "SCARD", f"seckill:order:{voucher}")),
        "ledger": int(redis(args, "HLEN", f"seckill:ledger:{voucher}")),
    }


def create_sessions(args):
    tokens = []
    for suffix in secrets.SystemRandom().sample(range(100_000_000), args.users):
        phone = f"199{suffix:08d}"
        code = f"{secrets.randbelow(1_000_000):06d}"
        if redis(args, "SET", f"login:code:{phone}", code, "EX", "60") != "OK":
            raise RuntimeError("Could not write a login fixture to local Redis")
        result = request(args.port, "/user/login", "POST", body={"phone": phone, "code": code})
        token = result.get("data")
        if result.get("success") is not True or not isinstance(token, str) or not token:
            raise RuntimeError(f"Fixture login failed (code {result.get('code')})")
        tokens.append(token)
    return tokens


def submit_orders(args, tokens):
    start = Barrier(len(tokens), timeout=30)

    def submit(token):
        start.wait()
        result = request(args.port, f"/voucher-order/seckill/{args.voucher}", "POST", token)
        return token, result

    with ThreadPoolExecutor(max_workers=len(tokens)) as pool:
        return list(pool.map(submit, tokens))


def confirm_orders(args, orders):
    deadline = time.monotonic() + args.wait_seconds

    def confirm(order):
        token, order_id = order
        while time.monotonic() < deadline:
            result = request(args.port, f"/voucher-order/result/{order_id}", token=token)
            data = result.get("data") or {}
            status = data.get("queueState")
            if result.get("success") is not True:
                return f"HTTP_API_ERROR_{result.get('code')}"
            if status != "QUEUING":
                if status == "SUCCESS" and str(data.get("orderId")) != str(order_id):
                    return "ORDER_ID_MISMATCH"
                return status or "MISSING_STATE"
            time.sleep(0.4)
        return "TIMEOUT"

    with ThreadPoolExecutor(max_workers=min(len(orders), 32)) as pool:
        return Counter(pool.map(confirm, orders))


def run(args):
    before = snapshot(args)
    if before["stock"] <= 0 or before["buyers"] or before["ledger"]:
        raise RuntimeError(f"Expected an unused voucher with positive Redis stock, got {before}")

    tokens = create_sessions(args)
    replies = submit_orders(args, tokens)
    orders = [
        (token, result["data"])
        for token, result in replies
        if result.get("success") is True and result.get("data")
    ]
    rejected = Counter(result.get("code") for _, result in replies if result.get("success") is not True)
    print(f"Accepted: {len(orders)}; rejection codes: {dict(rejected)}")

    expected = min(args.users, before["stock"])
    expected_rejections = args.users - expected
    if (len(orders) != expected or rejected[5001] != expected_rejections
            or sum(rejected.values()) != expected_rejections):
        raise RuntimeError(f"Expected {expected} accepted and {expected_rejections} stock rejections")
    if len({order_id for _, order_id in orders}) != len(orders):
        raise RuntimeError("Different requests received the same order ID")

    states = confirm_orders(args, orders)
    print(f"Order states: {dict(states)}")
    if states != Counter({"SUCCESS": expected}):
        raise RuntimeError("At least one accepted order did not reach a persisted state")

    after = snapshot(args)
    print(f"Redis: {after}")
    if after != {"stock": before["stock"] - expected, "buyers": expected, "ledger": expected}:
        raise RuntimeError("Redis stock, buyers, or ledger count differs from confirmed orders")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voucher", type=int, default=100)
    parser.add_argument("--users", type=int, default=200)
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--redis-port", type=int, default=6379)
    parser.add_argument("--redis-cli", default="redis-cli")
    parser.add_argument("--wait-seconds", type=int, default=30)
    args = parser.parse_args()
    if min(args.voucher, args.users, args.wait_seconds) <= 0:
        parser.error("voucher, users and wait-seconds must be positive")
    try:
        run(args)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
