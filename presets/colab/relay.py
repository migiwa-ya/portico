"""Fixed wiring for the socket-activated Linux relay. No deployment imports."""

from .colab_policy import CONFIG, CONNECT_FD, CONTROL_FD, LISTEN, colab_policy, control_path


def listeners(root, config, socket_metadata):
    path = control_path(root)
    socket_metadata(path, config["lane_uid"])
    return {CONNECT_FD: LISTEN, CONTROL_FD: path}


def build_proxy(factory, config, resolvers):
    return factory(config["lane_uid"], resolvers, config["fixed_addresses"], policy=colab_policy(),
                   event_prefix="colab_egress_")


async def serve(proxy, channels):
    await proxy.serve(channels[CONNECT_FD], channels[CONTROL_FD])
