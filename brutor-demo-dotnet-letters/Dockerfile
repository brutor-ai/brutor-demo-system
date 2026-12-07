# Brutor Demo System: the .NET letters agent (Enterprise Edition scene).
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS build
WORKDIR /src
COPY BrutorDemoDotnetLetters.csproj ./
# The runtime hooks and workload identity packages: demo.sh stages their .nupkg files in packages/
# until they are on nuget.org; restore reads that folder first.
COPY packages/ /packages/
RUN dotnet restore --source /packages --source https://api.nuget.org/v3/index.json
COPY Program.cs ./
RUN dotnet publish -c Release --no-restore -o /out

FROM mcr.microsoft.com/dotnet/runtime:8.0
# A fixed user id: SPIRE's unix workload attestor tells the agents apart by it.
RUN groupadd --system --gid 10103 agent \
    && useradd --system --uid 10103 --gid agent --home-dir /app --shell /usr/sbin/nologin agent \
    && mkdir -p /app /letters-root && chown -R agent:agent /app /letters-root
WORKDIR /app
COPY --from=build /out/ ./
ENV LETTERS_ROOT=/letters-root
USER agent
ENTRYPOINT ["dotnet", "brutor-demo-dotnet-letters.dll"]
CMD ["scene"]
