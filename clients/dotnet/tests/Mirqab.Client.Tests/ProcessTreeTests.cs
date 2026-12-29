namespace Mirqab.Client.Tests;

public class ProcessTreeTests
{
    [Theory]
    [InlineData("4242 (mirqab) S 17 4242 4242 0 -1", 'S', 17, false)]
    [InlineData("4242 (mirqab) Z 1 4242 4242 0 -1", 'Z', 1, true)]
    [InlineData("4242 (mirqab) X 0 -1 -1 0 -1", 'X', 0, true)]
    [InlineData("4242 (a) Z (b) S 17 4242 4242 0 -1", 'S', 17, false)]
    [InlineData("4242 (a) S (b) Z 1 4242 4242 0 -1", 'Z', 1, true)]
    public void Reads_the_state_after_the_command_name(string line, char state, int parentId, bool hasExited)
    {
        var stat = ProcessTree.ParseStat(line);

        Assert.Equal(state, stat.State);
        Assert.Equal(parentId, stat.ParentId);
        Assert.Equal(hasExited, stat.HasExited);
    }
}
