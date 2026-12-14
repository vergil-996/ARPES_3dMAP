"""Matched synthetic maps: a hollow pocket and a filled distractor trade places."""
import numpy as np


def pocket_pair(seed):
    random = np.random.default_rng(seed)
    size = 96
    positions = [(row, column) for row in (17, 48, 78) for column in (17, 48, 78)
                 if (row, column) != (48, 48)]
    first, second = random.choice(len(positions), 2, replace=False)
    centers = [np.array(positions[index]) + random.integers(-3, 4, 2) for index in (first, second)]
    horizontal, vertical = np.indices((size, size))
    base = random.uniform(0, 0.025, (size, size))
    base += 1.25 * np.exp(-((horizontal - 47)**2 + (vertical - 47)**2) / 36)
    radius = int(random.integers(8, 11))
    distance = np.hypot(*np.mgrid[-12:13, -12:13])
    pocket = np.exp(-((distance - radius) / 1.4)**2)
    solid = np.exp(-(distance / 6)**2)
    for target, other in (centers, centers[::-1]):
        image = base.copy()
        for center, values in ((target, pocket), (other, solid)):
            image[tuple(slice(index - 12, index + 13) for index in center)] = values
        truth = np.hypot(horizontal - target[0], vertical - target[1]) < radius
        yield image, truth


def plot_context(image):
    return dict(view="3d", data=image[:, :, None],
                coords={"X": np.linspace(-1, 1, image.shape[0]),
                        "Y": np.linspace(-1, 1, image.shape[1]), "E": np.array([0.])})


def write_pocket_source(path, seed=0):
    image, truth = next(pocket_pair(seed))
    coords = plot_context(image)["coords"]
    stack = image[:, :, None, None] * np.linspace(.1, 1, 9)[None, None, :, None]
    np.savez(path, sample=stack * np.array([1., 2., 3.]), kx=coords["X"], ky=coords["Y"],
             E=np.linspace(1, -1, 9), time=[-1., 0., 2.], axis_mapping_version=1,
             axis_order=["X", "Y", "E", "T"])
    return truth
