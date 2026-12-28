# Portico glossary

- A **preset** groups features you select at deployment. Its `preset.json` declares lanes, deployment settings sections, and required files.
- A **lane** groups work that shares a dedicated OS account and worker runtime. One lane can provide multiple seats.
- A **seat** is a public option you select with `model` in a request. For example, if you select `colab-t4`, the `colab-gpu` lane runs the request on that hardware type.
- An **adapter** provides a common interface across external services or secret sources. A [secret source adapter](../adapters/) validates key references and retrieves values when the key bridge requests them.
- A **driver** is a registration function that takes a lane’s registry entry and definition, validates destinations and seat capabilities, and builds the runtime definition. Multiple lanes can share a driver.
- A **section** is a top-level deployment setting. An implementation registered for each OS validates the setting and generates services.
- A **hook** runs additional code at a fixed point in shared processing. For example, register a hook on a lane or driver to extend a deployment template or specify how the worker sends requests.
